"""Command toolbar lifecycle and terminal integration tests."""

import contextlib
import copy
import errno
import gc
import io
import itertools
import os
import re
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from types import SimpleNamespace
from unittest import mock

import pytest
from prompt_toolkit.application import create_app_session, get_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.typeahead import get_typeahead
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.renderer import Renderer
from prompt_toolkit.shortcuts import PromptSession
from prompt_toolkit.styles import Style
from rich.table import Table

import cmd2.cmd2
from cmd2 import Cmd, Color, ToolbarMode, command_toolbar
from cmd2 import rich_utils as ru
from cmd2 import string_utils as su
from cmd2.py_bridge import PyBridge
from cmd2.utils import StdSim

from .conftest import RecordingOutput, Terminal, interrupt_at
from .test_cmd2 import RendersOnce
from .test_pager import send_keys, wait_for_pager, wait_while_running
from .toolbar.support import ContendedLock


def test_command_toolbar_refresh_and_output(toolbar_app, monkeypatch) -> None:
    app, _, output = toolbar_app
    refreshed = threading.Event()
    state = ["BEFORE"]
    threads = []

    def toolbar():
        threads.append(threading.current_thread())
        return state[0]

    def observe(ui):
        # A frame writes only the cells which changed, so "AFTER" drawn over "BEFORE" skips the R. The whole word is
        # written only when the toolbar is drawn again in full, as after output printed above it, and output which is
        # printed as the display stops is followed by no toolbar. So what the toolbar shows is read from the frame.
        screen, size = ui.renderer._last_screen, ui.renderer._last_size
        if screen is None or size is None:
            return
        for row in range(screen.height):
            if "".join(screen.data_buffer[row][column].char for column in range(size.columns)).startswith("AFTER"):
                refreshed.set()

    app.main_session.bottom_toolbar = toolbar
    app.main_session.app.after_render += observe
    monkeypatch.setattr(sys, "stdout", output)
    original_stderr = sys.stderr
    with app._command_toolbar_context():
        assert threading.current_thread() is threading.main_thread()
        assert get_app() is app._command_toolbar.app
        assert sys.stderr is original_stderr  # Keep redirected stderr separate.
        app.poutput("command output")
        print("standard output", end="")  # Flush unterminated output on exit.
        state[0] = "AFTER"
        assert refreshed.wait(2)

    assert "command output\n" in output.getvalue()
    assert "standard output" in output.getvalue()
    assert all(thread is not threading.main_thread() and not thread.is_alive() for thread in threads)
    assert app.stdout is output
    assert sys.stdout is output
    assert app._command_toolbar is None


@pytest.mark.parametrize(
    ("term", "own_output", "drawn"),
    [
        pytest.param("dumb", False, False, id="dumb"),
        pytest.param("unknown", False, False, id="unknown"),
        pytest.param("DUMB", False, False, id="DUMB"),
        pytest.param("xterm", False, True, id="xterm"),
        # prompt-toolkit judges the terminal by TERM only where a session has no output of its own.
        pytest.param("dumb", True, True, id="dumb, but an output of its own"),
    ],
)
def test_command_toolbar_draws_nothing_where_the_prompt_is_drawn_for_a_dumb_terminal(
    toolbar_app, monkeypatch, term, own_output, drawn
) -> None:
    """A terminal which prompt-toolkit takes for a dumb one is given a plain prompt, with no toolbar.

    Such a terminal cannot follow the cursor movement which a display draws with, so none is started while a command
    runs either, and the built-in pager, which draws on that display, is not used.
    """
    app, pipe, _ = toolbar_app
    if not own_output:
        # As cmd2 makes its session where its stdout is sys.stdout, with no output of its own. This one writes to the
        # output of the app session which the fixture made.
        app.main_session = PromptSession(input=pipe, bottom_toolbar="STATUS", refresh_interval=0.01)
    app.use_builtin_pager = True
    monkeypatch.setenv("TERM", term)
    monkeypatch.setattr(app, "stdin", Terminal())
    with (
        mock.patch("subprocess.Popen") as external,
        mock.patch.object(command_toolbar.CommandToolbar, "page", return_value=True) as page,
        app._command_toolbar_context(),
    ):
        assert (app._command_toolbar is not None) is drawn
        app.ppaged("row\n" * 200)
    assert page.called is drawn
    assert external.called is not drawn


class CookedModeSpy:
    """Stands in for the input's cooked_mode(), and records whether the terminal is in cooked mode."""

    def __init__(self) -> None:
        self.depth = 0

    @contextlib.contextmanager
    def __call__(self) -> Iterator[None]:
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1


def test_command_toolbar_keeps_the_terminal_raw_while_it_writes_above_the_toolbar(toolbar_app) -> None:
    """Output goes above the toolbar with the terminal left raw, and not put in cooked mode as run_in_terminal() does.

    In cooked mode the terminal driver itself acts on a Ctrl-Z or Ctrl-C typed meanwhile, and echoes what is typed. Such a
    Ctrl-Z stops the job without waiting for the reply to a cursor position request, which then reaches the shell.
    """
    app, pipe, output = toolbar_app
    # The input is given back as it was.
    with app._command_toolbar_context():
        assert "cooked_mode" in vars(pipe)
    assert "cooked_mode" not in vars(pipe)
    cooked = CookedModeSpy()
    written_cooked = []
    write = output.write

    def record(data: str) -> int:
        if "command output" in data:
            written_cooked.append(cooked.depth > 0)
        return write(data)

    with (
        mock.patch.object(pipe, "cooked_mode", cooked),
        mock.patch.object(output, "write", record),
    ):
        with app._command_toolbar_context():
            app.poutput("command output")
        assert pipe.cooked_mode is cooked
    assert written_cooked == [False]


def test_command_toolbar_still_hands_the_terminal_over_in_cooked_mode_to_stop(toolbar_app) -> None:
    """Ctrl-Z stops the job with the terminal in cooked mode, for a shell which does not set its own modes."""
    app, pipe, _ = toolbar_app
    cooked = CookedModeSpy()
    stopped_cooked = []
    stopped = threading.Event()

    def stop(_suspend_group: bool = True) -> None:
        stopped_cooked.append(cooked.depth > 0)
        stopped.set()

    with (
        mock.patch.object(pipe, "cooked_mode", cooked),
        mock.patch.object(command_toolbar, "suspend_process_group", stop),
        app._command_toolbar_context(),
    ):
        ui = app._command_toolbar.app
        ui.loop.call_soon_threadsafe(ui.suspend_to_background)
        assert stopped.wait(2)
    assert stopped_cooked == [True]
    assert cooked.depth == 0


def test_command_toolbar_redirected_output(toolbar_app, tmp_path) -> None:
    app, _, output = toolbar_app
    destination = tmp_path / "help.txt"
    with app._command_toolbar_context():
        app.onecmd_plus_hooks(f'help > "{destination}"')
    text = destination.read_text(encoding="utf-8")
    assert "Cmd2 Commands" in text
    assert "STATUS" not in text
    assert "Cmd2 Commands" not in output.getvalue()


def test_command_toolbar_redirection_survives_suspension(toolbar_app, tmp_path) -> None:
    app, _, output = toolbar_app
    destination = tmp_path / "output.txt"

    def command(statement, **kwargs):
        app.poutput("before")
        with app.suspend_bottom_toolbar():
            app.poutput("during")
        app.poutput("after")
        return False

    with mock.patch.object(app, "onecmd", side_effect=command), app._command_toolbar_context():
        toolbar = app._command_toolbar
        app.onecmd_plus_hooks(f'custom > "{destination}"')
        assert app._command_toolbar is toolbar
        assert toolbar.is_active
        app.poutput("terminal output")

    assert destination.read_text(encoding="utf-8") == "before\nduring\nafter\n"
    assert "before" not in output.getvalue()
    assert "during" not in output.getvalue()
    assert "after" not in output.getvalue()
    assert "terminal output" in output.getvalue()
    assert app.stdout is output


# Uppercase the ASCII heading without decoding UTF-8 box drawing using the child process's locale.
UPPERCASE_HELP = f'help | "{sys.executable}" -c "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().upper())"'


@pytest.mark.usefixtures("short_pipe_start_wait")
def test_command_toolbar_pipe_output(toolbar_app) -> None:
    app, _, output = toolbar_app
    with app._command_toolbar_context():
        app.onecmd_plus_hooks(UPPERCASE_HELP)
    assert "CMD2 COMMANDS" in output.getvalue()


class FileTerminal:
    """A real file that claims to be a terminal, so it owns a descriptor a subprocess can inherit."""

    def __init__(self, file) -> None:
        self.file = file

    def isatty(self) -> bool:
        return True

    def __getattr__(self, name):
        return getattr(self.file, name)


@pytest.mark.parametrize(("stdout_tty", "stderr_tty"), [(False, False), (True, False), (False, True), (True, True)])
def test_pipeline_process_group_selection(toolbar_app, tmp_path, monkeypatch, running_pipe_process, stdout_tty, stderr_tty):
    app, _, _ = toolbar_app
    with (tmp_path / "stdout").open("w+") as out, (tmp_path / "stderr").open("w+") as err:
        app.stdout = FileTerminal(out) if stdout_tty else out
        monkeypatch.setattr(sys, "stderr", FileTerminal(err) if stderr_tty else err)
        with mock.patch("subprocess.Popen", wraps=subprocess.Popen) as popen:
            app.onecmd_plus_hooks(f'help | "{sys.executable}" -S -c "import sys; print(sys.stdin.read())"')
        options = popen.call_args.kwargs
        # A stream claiming isatty() is insufficient: these files do not refer to our
        # controlling terminal, so no foreground handoff is safe. The pipeline is isolated
        # the ordinary way instead: a new process group on Windows, a new session on POSIX.
        isolation = "creationflags" if sys.platform == "win32" else "start_new_session"
        expected = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else True
        assert options[isolation] == expected
        assert options.keys().isdisjoint({"process_group", "start_new_session", "creationflags"} - {isolation})


@pytest.mark.usefixtures("short_pipe_start_wait")
@pytest.mark.parametrize("builtin_pager", [False, True])
def test_command_toolbar_pipe_process_inherits_terminal(toolbar_app, tmp_path, builtin_pager) -> None:
    app, _, _ = toolbar_app
    app.use_builtin_pager = builtin_pager
    destination = tmp_path / "terminal.txt"
    running = []
    readers = []

    def command(statement, **kwargs):
        # The pipe process owns the terminal, so the toolbar must have stepped aside.
        running.append(app._command_toolbar.app.is_running)
        assert app.main_session.app.layout is app.main_session.layout
        readers.append(app._cur_pipe_proc_reader)
        app.ppaged("piped")
        return False

    with destination.open("w+") as handle:
        app.stdout = FileTerminal(handle)
        with mock.patch.object(app, "onecmd", side_effect=command), app._command_toolbar_context():
            app.onecmd_plus_hooks(
                f'custom | "{sys.executable}" -S -c "import sys; sys.stdout.write(sys.stdin.read().upper())"'
            )
            # The terminal goes back to the toolbar once the pipe process has exited.
            assert app._command_toolbar.app.is_running
            assert app.stdout.proxy is not None

    assert running == [False]
    # A process given the terminal writes to it directly instead of through a captured pipe.
    assert readers[0]._proc.stdout is None
    assert "PIPED" in destination.read_text(encoding="utf-8")


def test_command_toolbar_binary_output(toolbar_app) -> None:
    app, _, output = toolbar_app
    data = "Unicode: 😇\n".encode()
    with app._command_toolbar_context():
        for byte in data:
            app.stdout.buffer.write(bytes([byte]))
        app.stdout.buffer.flush()
    assert "Unicode: 😇\n" in output.getvalue()


@pytest.fixture
def ctrl_c_app(toolbar_app) -> Iterator[tuple[Cmd, Terminal]]:
    """An app which gets Ctrl-C, as in cmdloop()."""
    app, _pipe, output = toolbar_app
    original = signal.signal(signal.SIGINT, app.sigint_handler)
    yield app, output
    signal.signal(signal.SIGINT, original)


def interrupt_queue(app: Cmd, monkeypatch: pytest.MonkeyPatch, nth: int = 1) -> list[bool]:
    """Send a Ctrl-C while text is put in the toolbar's queue. Return whether that was still being done as it was acted on."""
    queue = app.stdout.proxy._flush_queue
    put, put_locked, interrupt = queue.put, queue._put, app._raise_keyboard_interrupt
    puts = itertools.count(1)
    putting = False
    acted_on_while_putting = []

    def track_put(item: str) -> None:
        nonlocal putting
        putting = True
        try:
            put(item)
        finally:
            putting = False

    def put_and_interrupt(item: str) -> None:
        # The lock of the queue is held here
        if next(puts) == nth:
            signal.raise_signal(signal.SIGINT)
        put_locked(item)

    def raise_keyboard_interrupt() -> None:
        acted_on_while_putting.append(putting)
        if putting:
            # Output written now would wait for the lock for good
            raise KeyboardInterrupt
        interrupt()

    monkeypatch.setattr(queue, "put", track_put)
    monkeypatch.setattr(queue, "_put", put_and_interrupt)
    monkeypatch.setattr(app, "_raise_keyboard_interrupt", raise_keyboard_interrupt)
    return acted_on_while_putting


@pytest.mark.parametrize("nth", [1, 2], ids=["write", "flush"])
def test_ctrl_c_waits_for_a_write_above_the_toolbar(ctrl_c_app, monkeypatch, nth) -> None:
    """prompt-toolkit queues what goes above the toolbar.

    An exception within queue.put() can leave the lock of the queue held, and output written by the handler waits for that
    lock. The command hung for good either way.
    """
    app, output = ctrl_c_app
    with app._command_toolbar_context():
        acted_on_while_putting = interrupt_queue(app, monkeypatch, nth)
        with pytest.raises(KeyboardInterrupt):
            app.poutput("written")
        app.poutput("after")

    # The Ctrl-C was acted on once, and what was being written is there once.
    assert acted_on_while_putting == [False]
    assert output.getvalue().count("written") == 1
    assert "after" in output.getvalue()


def test_ctrl_c_during_a_write_above_the_toolbar_can_be_ignored(ctrl_c_app, monkeypatch) -> None:
    app, output = ctrl_c_app
    with app._command_toolbar_context():
        acted_on_while_putting = interrupt_queue(app, monkeypatch)
        with app.sigint_protection:
            app.poutput("written")
        app.poutput("after")

    assert acted_on_while_putting == []
    assert "written" in output.getvalue()
    assert "after" in output.getvalue()


def test_ctrl_c_does_not_wait_for_a_write_of_another_thread(ctrl_c_app, monkeypatch) -> None:
    """Nor does that thread act on the Ctrl-C."""
    app, _output = ctrl_c_app
    writing, interrupted = threading.Event(), threading.Event()
    with app._command_toolbar_context():
        proxy = app.stdout.proxy
        write = proxy.write

        def slow_write(data: str) -> int:
            writing.set()
            assert interrupted.wait(5)
            return write(data)

        monkeypatch.setattr(proxy, "write", slow_write)
        with ThreadPoolExecutor(1) as pool:
            written = pool.submit(app.stdout.write, "written\n")
            try:
                assert writing.wait(5)
                # This writes nothing, as the other thread is still writing
                app._redirecting = True
                with pytest.raises(KeyboardInterrupt):
                    signal.raise_signal(signal.SIGINT)
            finally:
                app._redirecting = False
                interrupted.set()
            written.result(5)


def test_ctrl_c_ends_a_write_to_the_terminal_while_the_toolbar_is_hidden(ctrl_c_app, monkeypatch) -> None:
    """The terminal may not be able to take the text, so the write must not have to end first."""
    app, output = ctrl_c_app
    write = output.write

    def full_terminal(data: str) -> int:
        if "written" in data:
            signal.raise_signal(signal.SIGINT)
        return write(data)

    with app._command_toolbar_context(), app.suspend_bottom_toolbar():
        monkeypatch.setattr(output, "write", full_terminal)
        with pytest.raises(KeyboardInterrupt):
            app.poutput("written")
    assert "written" not in output.getvalue()


def test_ctrl_c_adds_no_blank_line_above_the_toolbar(ctrl_c_app, monkeypatch, tmp_path) -> None:
    """The terminal shows no ^C while the toolbar is displayed, so a command which wrote nothing there left no line to end."""
    app, _output = ctrl_c_app

    def do_interrupted(_: object) -> None:
        signal.raise_signal(signal.SIGINT)

    app.do_interrupted = do_interrupted
    with app._command_toolbar_context():
        write = mock.MagicMock(name="write")
        monkeypatch.setattr(app.stdout.proxy, "write", write)
        app.onecmd_plus_hooks(f"interrupted > {su.quote(str(tmp_path / 'output.txt'))}")
    write.assert_not_called()


class ProtectionWhichACtrlCFollows(cmd2.utils.ContextFlag):
    """Signal protection which counts the times it ends, at one of which a Ctrl-C can arrive.

    cmd2's handler raises KeyboardInterrupt as soon as the protection is off, which is before __exit__() has returned.
    """

    def __init__(self) -> None:
        super().__init__()
        self.ended = 0
        self.interrupted_at: int | None = None

    def __exit__(self, *args: object) -> None:
        super().__exit__(*args)
        if not self:
            self.ended += 1
            if self.ended == self.interrupted_at:
                raise KeyboardInterrupt


def test_command_toolbar_is_stopped_whenever_a_ctrl_c_arrives(toolbar_app) -> None:
    """A Ctrl-C can arrive as soon as signal protection ends, which is before the next statement begins.

    Wherever protection ends around a command, the toolbar is stopped before the KeyboardInterrupt goes on. That ends
    the command loop, and a toolbar left running would keep the terminal in raw mode after it.
    """
    app, _, output = toolbar_app
    ui = app.main_session.app
    protection = app.sigint_protection = ProtectionWhichACtrlCFollows()
    with app._command_toolbar_context():
        assert app._command_toolbar is not None
    times = protection.ended
    assert times >= 2
    for at in range(1, times + 1):
        protection.ended, protection.interrupted_at = 0, at
        with pytest.raises(KeyboardInterrupt), app._command_toolbar_context():
            pass
        assert (at, ui.is_running, app._command_toolbar) == (at, False, None)
        assert app.stdout is output
        assert not any(thread.name == "cmd2-toolbar" for thread in threading.enumerate())


def until(condition, seconds: float) -> bool:
    """Wait for a condition which nothing announces, for some seconds at most, and say whether it holds."""
    deadline = time.monotonic() + seconds
    while not (holds := condition()) and time.monotonic() < deadline:
        time.sleep(0.005)
    return holds


@pytest.fixture
def default_sigint_handler() -> Iterator[None]:
    """Python's own handler for SIGINT, as an application has which does not call cmdloop()."""
    handler = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, handler)


@pytest.mark.parametrize("arrives", ["as its thread has started", "as its thread ends"])
def test_pager_display_outside_the_command_loop_is_stopped_whenever_a_ctrl_c_arrives(
    plain_app, monkeypatch, default_sigint_handler, arrives
) -> None:
    """Only cmdloop() has cmd2 handle SIGINT. Python's handler raises wherever the main thread is, and knows no protection."""
    app, pipe, output = plain_app
    app.use_builtin_pager = True
    ui = app.main_session.app
    before = borrowed_settings(ui)
    if arrives == "as its thread has started":
        start = threading.Thread.start

        def start_and_interrupt(thread) -> None:
            start(thread)
            if thread.name == "cmd2-toolbar":
                signal.raise_signal(signal.SIGINT)

        monkeypatch.setattr(threading.Thread, "start", start_and_interrupt)
    else:
        join = threading.Thread.join

        def interrupt_and_join(thread, timeout=None) -> None:
            if thread.name == "cmd2-toolbar":
                signal.raise_signal(signal.SIGINT)
            join(thread, timeout)

        monkeypatch.setattr(threading.Thread, "join", interrupt_and_join)
    try:
        with pytest.raises(KeyboardInterrupt):
            page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
        # One which has only just started need not run the application yet.
        assert not any(thread.name == "cmd2-toolbar" for thread in threading.enumerate())
        assert borrowed_settings(ui) == before
        assert app.stdout is output
        assert app._pager_display is None
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        monkeypatch.undo()
        for thread in threading.enumerate():
            if thread.name == "cmd2-toolbar":
                assert wait_while_running(lambda seconds: until(lambda: ui.is_running, seconds))
                ui.loop.call_soon_threadsafe(ui.exit)
                thread.join(5)


def test_ctrl_c_before_it_is_held_off_leaves_no_protection_behind(plain_app, monkeypatch, default_sigint_handler) -> None:
    """Python's handler can raise until it has been replaced. Were protection left on, every later Ctrl-C would be ignored."""
    app, _, _ = plain_app
    getsignal = signal.getsignal

    def interrupted_getsignal(signum: int) -> object:
        monkeypatch.setattr(signal, "getsignal", getsignal)
        signal.raise_signal(signal.SIGINT)
        return getsignal(signum)

    monkeypatch.setattr(signal, "getsignal", interrupted_getsignal)
    with pytest.raises(KeyboardInterrupt), app._display_protection:
        pytest.fail("The work began")
    assert not app.sigint_protection
    assert getsignal(signal.SIGINT) is signal.default_int_handler


def test_ctrl_c_is_held_off_whichever_handler_it_has(plain_app) -> None:
    """The handler is given it once the work is done, however often it arrived, and is in place again by then."""
    app, _, _ = plain_app
    calls = []

    def handler(signum, frame) -> None:
        calls.append((signum, frame is not None, signal.getsignal(signal.SIGINT) is handler, bool(app.sigint_protection)))

    original = signal.signal(signal.SIGINT, handler)
    try:
        with app._display_protection:
            with app._display_protection:
                signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)
            assert app.sigint_protection
            assert not calls
        assert calls == [(signal.SIGINT, True, True, False)]
        with app._display_protection:
            pass
        assert len(calls) == 1

        # It is given it as well when the work fails.
        def fail() -> None:
            with app._display_protection:
                signal.raise_signal(signal.SIGINT)
                raise OSError("gone")

        with pytest.raises(OSError, match="gone"):
            fail()
        assert len(calls) == 2

        # cmd2's own handler heeds signal protection by itself, and one which Python does not call can not be held off.
        for in_place in (app.sigint_handler, signal.SIG_IGN):
            signal.signal(signal.SIGINT, in_place)
            with app._display_protection:
                assert app.sigint_protection
                assert signal.getsignal(signal.SIGINT) == in_place

        # Nothing which another thread does is interrupted by one, and the main thread is not to miss it.
        signal.signal(signal.SIGINT, handler)
        seen = []

        def hold_off() -> None:
            with app._display_protection:
                seen.append((bool(app.sigint_protection), signal.getsignal(signal.SIGINT)))

        thread = threading.Thread(target=hold_off)
        thread.start()
        thread.join(5)
        assert seen == [(False, handler)]
    finally:
        signal.signal(signal.SIGINT, original)


class LockWhichACtrlCFollows:
    """A lock which counts the times its thread takes it and gives it up, at one of which a Ctrl-C can arrive.

    Those under signal protection are not counted, since cmd2's handler raises nothing there. A Ctrl-C which arrives as
    the lock is taken raises KeyboardInterrupt before it is held, and one which arrives as it is given up, after.
    """

    def __init__(self, app: Cmd) -> None:
        self.app = app
        self.lock = app._pager_lock
        self.thread = threading.get_ident()
        self.uses = 0
        self.interrupted_at: int | None = None
        # How many times Ctrl-C is pressed. A second one arrives at the next use, which can be while the first is dealt with.
        self.presses = 1

    def _use(self) -> None:
        if threading.get_ident() == self.thread and not self.app.sigint_protection:
            self.uses += 1
            if self.interrupted_at is not None and 0 <= self.uses - self.interrupted_at < self.presses:
                raise KeyboardInterrupt

    def __enter__(self) -> bool:
        self._use()
        return self.lock.acquire()

    def __exit__(self, *args: object) -> None:
        self.lock.release()
        self._use()


@pytest.mark.parametrize("arrives", ["as signal protection ends", "as the lock is taken or given up", "twice, as the lock is"])
def test_command_toolbar_keeps_no_state_wherever_a_ctrl_c_arrives(toolbar_app, arrives) -> None:
    """A Ctrl-C can arrive at any statement which signal protection does not cover.

    Wherever one arrives around a command which lends the terminal out, the toolbar is stopped, and nothing is left
    which would keep the next command's toolbar or the pager's own display from starting: no reservation for a toolbar
    which is starting, and no count of a suspension which has ended. That holds for a second Ctrl-C which arrives
    while what the first one found done is undone.
    """
    app, _, output = toolbar_app
    ui = app.main_session.app
    if arrives == "as signal protection ends":
        points = app.sigint_protection = ProtectionWhichACtrlCFollows()
        counter = "ended"
    else:
        points = app._pager_lock = LockWhichACtrlCFollows(app)
        points.presses = 2 if arrives.startswith("twice") else 1
        counter = "uses"

    def run_command() -> None:
        with app._command_toolbar_context(), app.suspend_bottom_toolbar():
            pass

    run_command()
    total = getattr(points, counter)
    assert total >= 4
    for at in range(1, total + 1):
        setattr(points, counter, 0)
        points.interrupted_at = at
        with pytest.raises(KeyboardInterrupt):
            run_command()
        points.interrupted_at = None
        state = (ui.is_running, app._command_toolbar, app._command_toolbar_starting, app._toolbar_suspensions)
        assert (at, *state) == (at, False, None, None, [])
        assert app.stdout is output
        # The next command has its toolbar.
        with app._command_toolbar_context():
            assert app._command_toolbar is not None


@pytest.mark.parametrize("handler", ["cmd2", "python"])
def test_suspension_keeps_no_state_wherever_a_ctrl_c_arrives(plain_app, handler) -> None:
    """A Ctrl-C can also arrive as a suspension ends, before there is signal protection to hold it off.

    A suspension left counted would keep the toolbar and the pager's own display from starting for as long as the
    application runs. The lock left held would have every other thread wait for it.
    """
    app, _, _ = plain_app

    def suspend() -> None:
        with app.suspend_bottom_toolbar():
            pass

    def lock_is_free() -> bool:
        taken = app._pager_condition.acquire(timeout=0.1)
        if taken:
            app._pager_condition.release()
        return taken

    in_place = app.sigint_handler if handler == "cmd2" else signal.default_int_handler
    original = signal.signal(signal.SIGINT, in_place)
    try:
        suspend()
        total = interrupt_at(None, suspend)
        interrupted = 0
        for point in range(1, total + 1):
            try:
                interrupt_at(point, suspend)
            except KeyboardInterrupt:
                interrupted += 1
            assert (point, app._toolbar_suspensions) == (point, [])
            assert not app.sigint_protection
            assert signal.getsignal(signal.SIGINT) == in_place
            with ThreadPoolExecutor() as executor:
                assert (point, executor.submit(lock_is_free).result()) == (point, True)
        assert interrupted > total // 3
    finally:
        signal.signal(signal.SIGINT, original)


class ProtectionWhichACtrlCComesBefore:
    """Signal protection for a display which a Ctrl-C can arrive just before, as Python enters the function which begins it."""

    def __init__(self, app: Cmd) -> None:
        self.app = app
        self.protection = app._display_protection
        self.begun = 0
        self.interrupted_at: int | None = None

    def finishing(self, step: Callable[[], None]) -> object:
        return cmd2.cmd2._Finishing(self, step)

    def __enter__(self) -> None:
        if threading.current_thread() is threading.main_thread() and not self.app.sigint_protection:
            self.begun += 1
            if self.begun == self.interrupted_at:
                raise KeyboardInterrupt
        self.protection.__enter__()

    def __exit__(self, *args: object) -> None:
        self.protection.__exit__(*args)


@pytest.mark.parametrize("flow", ["command", "lends the terminal out", "pager", "pager of its own"])
def test_display_is_stopped_when_a_ctrl_c_arrives_before_it_can_be_held_off(request, monkeypatch, flow) -> None:
    """Whatever a Ctrl-C cuts short before its signal protection has begun is still done before the exception goes on."""
    app, pipe, output = request.getfixturevalue("plain_app" if flow == "pager of its own" else "toolbar_app")
    app.use_builtin_pager = True
    ui = app.main_session.app
    before = borrowed_settings(ui)
    protection = app._display_protection = ProtectionWhichACtrlCComesBefore(app)

    def run() -> None:
        if flow == "pager of its own":
            page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
            return
        with app._command_toolbar_context():
            if flow == "pager":
                page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
            elif flow == "lends the terminal out":
                with app.suspend_bottom_toolbar():
                    pass

    run()
    total = protection.begun
    assert total >= 2
    for at in range(1, total + 1):
        protection.begun, protection.interrupted_at = 0, at
        with pytest.raises(KeyboardInterrupt):
            run()
        protection.interrupted_at = None
        state = (
            ui.is_running,
            app._command_toolbar,
            app._pager_display,
            app._command_toolbar_starting,
            app._toolbar_suspensions,
        )
        assert (at, *state) == (at, False, None, None, None, [])
        assert app.stdout is output
        assert borrowed_settings(ui) == before


@pytest.mark.parametrize("flow", ["lends the terminal out", "pager"])
def test_command_which_goes_on_after_a_ctrl_c_keeps_its_toolbar(toolbar_app, monkeypatch, flow) -> None:
    """A command can catch the KeyboardInterrupt. Its toolbar is back then, and can be suspended and paged in again."""
    app, pipe, _ = toolbar_app
    app.use_builtin_pager = True

    def run() -> None:
        if flow == "pager":
            page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
        else:
            with app.suspend_bottom_toolbar():
                pass

    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        protection = app._display_protection = ProtectionWhichACtrlCComesBefore(app)
        run()
        total = protection.begun
        assert total >= 2
        for at in range(1, total + 1):
            protection.begun, protection.interrupted_at = 0, at
            with pytest.raises(KeyboardInterrupt):
                run()
            protection.interrupted_at = None
            assert (at, toolbar._pausers, toolbar._paging, toolbar._suspensions) == (at, 0, [], 0)
            assert (at, toolbar.is_active) == (at, True)


def test_ctrl_c_leaves_a_pager_on_another_thread_working_whichever_handler_it_has(plain_app, monkeypatch) -> None:
    """The main thread can write above a pager which another thread has open where cmdloop() has not installed cmd2's handler.

    Python's handler raises KeyboardInterrupt wherever the main thread is. Within the queue which holds the output that
    left the lock of the queue held, and neither could anything be written after it nor the pager be closed.
    """
    app, pipe, _ = plain_app
    happened = []

    def handler(signum: int, frame: object) -> None:
        happened.append("Ctrl-C")
        raise KeyboardInterrupt

    original = signal.signal(signal.SIGINT, handler)
    try:
        with background_pager(app, pipe, monkeypatch) as paging:
            queue = app.stdout.proxy._flush_queue
            put_locked = queue._put

            def put_and_interrupt(item: str) -> None:
                monkeypatch.setattr(queue, "_put", put_locked)
                signal.raise_signal(signal.SIGINT)
                put_locked(item)
                happened.append("written")

            monkeypatch.setattr(queue, "_put", put_and_interrupt)
            with pytest.raises(KeyboardInterrupt):
                app.poutput("written beside the pager")
            assert happened == ["written", "Ctrl-C"]
            assert signal.getsignal(signal.SIGINT) is handler
            # The display's own thread takes the lock for a moment as well, to get what was written
            assert queue.mutex.acquire(timeout=5)
            queue.mutex.release()
            send_keys(app, pipe, "q")
            paging.result(timeout=5)
    finally:
        signal.signal(signal.SIGINT, original)


@pytest.mark.parametrize("handler", ["cmd2", "python"])
def test_ctrl_c_while_a_redirection_is_set_up_leaves_no_redirection_behind(plain_app, monkeypatch, handler) -> None:
    """The command's output is redirected before what restores it is known, so a Ctrl-C waits for both."""
    app, _, output = plain_app
    app._raise_keyboard_interrupt = signal.default_int_handler
    setup = app._setup_redirection

    def set_up_and_interrupt(statement):
        state = setup(statement)
        signal.raise_signal(signal.SIGINT)
        return state

    monkeypatch.setattr(app, "_setup_redirection", set_up_and_interrupt)
    original = signal.signal(signal.SIGINT, app.sigint_handler if handler == "cmd2" else signal.default_int_handler)
    try:
        app.onecmd_plus_hooks(f"help > {os.devnull}")
    finally:
        signal.signal(signal.SIGINT, original)
    assert app.stdout is output
    assert not app._redirecting


def test_command_toolbar_which_cannot_start_keeps_the_reservation_of_the_thread_which_can(toolbar_app) -> None:
    """A Ctrl-C which arrives as a toolbar is refused gives up no reservation, which is another thread's."""
    app, _, _ = toolbar_app
    protection = app.sigint_protection = ProtectionWhichACtrlCFollows()
    another_thread = threading.get_ident() + 1
    app._command_toolbar_starting = another_thread
    protection.interrupted_at = 1
    with pytest.raises(KeyboardInterrupt):
        app._start_command_toolbar()
    assert app._command_toolbar_starting == another_thread
    assert app._command_toolbar is None


def test_suspension_which_cannot_be_counted_is_not_taken_off_the_count(toolbar_app) -> None:
    """A suspension is taken off the count only once it is on it."""
    app, _, _ = toolbar_app

    lock = app._pager_lock

    class Unavailable:
        def __enter__(self) -> None:
            app._pager_lock = lock
            raise RuntimeError("cannot be taken")

        def __exit__(self, *args: object) -> None:
            pytest.fail("It was given up")

    app._pager_lock = Unavailable()
    with pytest.raises(RuntimeError, match="cannot be taken"), app.suspend_bottom_toolbar():
        pytest.fail("The terminal was lent out")
    assert not app._toolbar_suspensions
    assert not app.sigint_protection


def test_command_toolbar_interrupt_uses_signal_handler(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    interrupted = threading.Event()
    signal_target = "_thread.interrupt_main" if sys.platform == "win32" else "cmd2.command_toolbar.os.killpg"
    with mock.patch(signal_target, side_effect=lambda *_: interrupted.set()) as interrupt:
        with app._command_toolbar_context():
            pipe.send_text("\x03")
            assert interrupted.wait(2)
        interrupt.assert_called_once()
        if sys.platform != "win32":
            # Reach subprocesses a command started, as the terminal driver would.
            import os
            import signal

            assert interrupt.call_args.args == (os.getpgrp(), signal.SIGINT)


def test_command_toolbar_interrupt_discards_cancelled_typeahead(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    interrupted = threading.Event()
    received = threading.Event()
    signal_target = "_thread.interrupt_main" if sys.platform == "win32" else "cmd2.command_toolbar.os.killpg"
    with mock.patch(signal_target, side_effect=lambda *_: interrupted.set()), app._command_toolbar_context():
        toolbar = app._command_toolbar

        def key_processed(_):
            if "".join(key.data for key in toolbar._keys).endswith("kept\n"):
                received.set()

        toolbar.app.key_processor.after_key_press += key_processed
        pipe.send_text("cancelled\n\x03")
        assert interrupted.wait(2)
        # Input entered after the interrupt should still reach the next prompt.
        pipe.send_text("kept\n")
        assert received.wait(2)

    assert app._read_raw_input("Next: ", app.main_session) == "kept"


@pytest.mark.parametrize(("supported", "enabled"), [(True, True), (True, False), (False, True)])
def test_command_toolbar_ctrl_z(toolbar_app, supported, enabled) -> None:
    app, pipe, _ = toolbar_app
    app.main_session.enable_suspend = enabled
    processed = threading.Event()
    with (
        mock.patch("cmd2.command_toolbar.suspend_to_background_supported", return_value=supported),
        app._command_toolbar_context(),
    ):
        toolbar = app._command_toolbar
        toolbar.app.key_processor.after_key_press += lambda _: processed.set()
        with mock.patch.object(toolbar.app, "suspend_to_background") as suspend:
            pipe.send_text("\x1a")
            assert processed.wait(2)
            if supported and enabled:
                suspend.assert_called_once_with()
            else:
                suspend.assert_not_called()

    keys = get_typeahead(pipe)
    assert [key.key for key in keys] == ([] if supported and enabled else [Keys.ControlZ])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX job control")
@pytest.mark.parametrize("stopped", [True, False])
def test_suspend_process_group_waits_for_the_stop_to_take_its_thread(stopped) -> None:
    """The sender sleeps until the stop reaches it, or gives up once nothing has happened.

    A stop shows as time passing while asleep, so a clock that jumps across the first sleep
    stands in for a job that was stopped and then resumed. A signal that was ignored, or
    discarded for an orphaned group, lets the clock advance only by what was slept.
    """
    import signal

    clock = [100.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += 5.0 if stopped and len(sleeps) == 1 else seconds

    with (
        mock.patch("cmd2.command_toolbar.time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)),
        mock.patch("cmd2.command_toolbar.os.kill") as kill,
    ):
        command_toolbar.suspend_process_group()
    kill.assert_called_once_with(0, signal.SIGTSTP)
    if stopped:
        assert sleeps == [0.01]
    else:
        assert len(sleeps) > 1
        assert clock[0] >= 100.25 - 1e-6


def test_command_toolbar_suspends_through_its_own_stop(toolbar_app) -> None:
    """Ctrl-Z during a command stops the process with the helper which holds the display's thread."""
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        assert vars(toolbar.app)["suspend_to_background"] == toolbar._suspend_to_background
        with mock.patch("cmd2.command_toolbar.run_in_terminal") as run_in_terminal:
            toolbar.app.suspend_to_background(suspend_group=False)

    (stop,) = run_in_terminal.call_args.args
    assert stop.func is command_toolbar.suspend_process_group
    assert stop.args == (False,)


def test_command_toolbar_script_output_has_no_batching_delay(toolbar_app) -> None:
    app, _, output = toolbar_app
    sleep = mock.Mock()

    def command(statement, **kwargs):
        app.poutput("script output")
        return False

    # Observe requested sleeps instead of depending on the machine's execution speed.
    with (
        mock.patch("prompt_toolkit.patch_stdout.time", SimpleNamespace(sleep=sleep)),
        mock.patch.object(app, "onecmd", side_effect=command),
        app._command_toolbar_context(),
    ):
        app.runcmds_plus_hooks(["custom"] * 10)

    assert output.getvalue().count("script output\n") == 10
    assert all(call.args[0] == 0 for call in sleep.call_args_list)


def test_command_toolbar_suspension_and_nested_input(toolbar_app) -> None:
    app, pipe, output = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        with app.suspend_bottom_toolbar():
            assert not toolbar.app.is_running
            assert app.stdout.original is output
            assert app.stdout.proxy is None
            with app.suspend_bottom_toolbar():
                assert not toolbar.app.is_running
        assert toolbar.app.is_running

        # Feed the nested prompt only after it has taken ownership of input.
        result = app._read_raw_input("Value: ", app.main_session, pre_run=lambda: pipe.send_text("answer\n"))
        assert result == "answer"
        assert toolbar.app.is_running


@pytest.mark.parametrize("launch", ["shell", "editor"])
def test_command_toolbar_suspended_for_shell_and_editor(toolbar_app, launch) -> None:
    """The shell command and the editor both hand the terminal to another program."""
    app, _, _ = toolbar_app
    app.editor = "vim"
    running = []

    def popen(*args, **kwargs):
        running.append(app._command_toolbar.app.is_running)
        return mock.Mock(returncode=0)

    with (
        mock.patch("subprocess.Popen", side_effect=popen),
        mock.patch("cmd2.utils.ProcReader"),
        app._command_toolbar_context(),
    ):
        if launch == "shell":
            app.do_shell("ls")
        else:
            app.run_editor("notes.txt")
        assert app._command_toolbar.app.is_running

    assert running == [False]


class CursorOutput(RecordingOutput):
    """Record moving the cursor up along with the text written."""

    def cursor_up(self, amount: int) -> None:
        self.stdout.write(f"<up {amount}>")


@pytest.mark.parametrize(
    ("writes", "expected"),
    [
        pytest.param(["one\n", "two\nthree\n"], "one\ntwo\nthree\n", id="finished lines are written as they are"),
        pytest.param(
            ["Working...", " finished\n"],
            "Working...\r\n<up 1>Working... finished\n",
            id="an unfinished line is ended for the toolbar and continued",
        ),
        pytest.param(
            ["\rprogress 10%", "\rprogress 20%", "\n"],
            "\rprogress 10%\r\n<up 1>\rprogress 10%\rprogress 20%\r\n<up 1>\rprogress 20%\n",
            id="a redrawn progress line is continued from its last carriage return",
        ),
        pytest.param(
            ["progress 10%\r", "progress 20%\r", "done\n"],
            "progress 10%\r\r\n<up 1>\rprogress 20%\r\r\n<up 1>\rdone\n",
            id="a line ending in a carriage return is still unfinished",
        ),
        pytest.param(["one\n\r", "two\n"], "one\n\rtwo\n", id="a carriage return on an empty row leaves nothing unfinished"),
        pytest.param(
            ["x" * 200, "END\n"],
            "x" * 200 + "\r\n<up 3>" + "x" * 200 + "END\n",
            id="a wrapped line is continued from the row it started on",
        ),
        pytest.param(
            ["y" * 80, "Z\n"],
            "y" * 80 + "\r\n<up 1>" + "y" * 80 + "Z\n",
            id="a line as wide as the screen has not wrapped yet",
        ),
        pytest.param(
            ["漢" * 41, "END\n"],
            "漢" * 41 + "\r\n<up 2>" + "漢" * 41 + "END\n",
            id="wide characters take two columns",
        ),
        pytest.param(
            ["\x1b[31mred\x1b]8;;http://example.com\x07", " still\x1b[0m\n"],
            "\x1b[31mred\x1b]8;;http://example.com\x07\r\n<up 1>\x1b[31mred\x1b]8;;http://example.com\x07 still\x1b[0m\n",
            id="escape sequences take no room and are written again",
        ),
        pytest.param(
            ["z" * (24 * 80 + 1), "END\n"],
            "z" * (24 * 80 + 1) + "\r\nEND\n",
            id="a line longer than the screen stays ended",
        ),
        pytest.param(
            ["z" * (23 * 80 + 1), "END\n"],
            "z" * (23 * 80 + 1) + "\r\nEND\n",
            id="a line which reaches the last row stays ended",
        ),
        pytest.param(
            ["z" * (23 * 80), "END\n"],
            "z" * (23 * 80) + "\r\n<up 23>" + "z" * (23 * 80) + "END\n",
            id="a line which stops above the last row is continued",
        ),
    ],
)
def test_stdout_proxy_continues_unfinished_lines(writes, expected) -> None:
    """Output which stops in the middle of a line survives the toolbar being drawn below it."""
    stream = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=CursorOutput(stream)):
        proxy = command_toolbar._ContextStdoutProxy()
        try:
            # No application is running, so each write reaches the output before the next.
            for text in writes:
                proxy._write_and_flush(None, text)
        finally:
            proxy.close()

    assert stream.getvalue() == expected


@pytest.mark.parametrize(
    ("width", "expected"),
    [
        pytest.param(22 * 80, "\r\n<up 22>" + "z" * (22 * 80) + "END\n", id="continued while the toolbar fits below it"),
        pytest.param(22 * 80 + 1, "\r\nEND\n", id="stays ended once the toolbar would scroll its first row off"),
    ],
)
def test_stdout_proxy_leaves_room_for_every_row_of_the_toolbar(width, expected) -> None:
    """A toolbar of several rows scrolls the screen sooner than one row does."""
    stream = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=CursorOutput(stream)):
        proxy = command_toolbar._ContextStdoutProxy(lambda: 2)
        try:
            proxy._write_and_flush(None, "z" * width)
            proxy._write_and_flush(None, "END\n")
        finally:
            proxy.close()

    assert stream.getvalue() == "z" * width + expected


def test_command_toolbar_tells_the_proxy_how_many_rows_it_takes(toolbar_app) -> None:
    app, _, _ = toolbar_app
    app.main_session.bottom_toolbar = "one\ntwo"
    # Nothing has been drawn yet.
    assert command_toolbar.CommandToolbar(app)._toolbar_rows() == 0
    with app._command_toolbar_context():
        assert app._command_toolbar._toolbar_rows() == 2
        assert app._command_toolbar._proxy._toolbar_rows() == 2


@pytest.mark.usefixtures("short_cursor_report_wait")
@pytest.mark.parametrize(
    ("toolbar_text", "drawn_rows", "room"),
    [
        pytest.param("one\ntwo", 2, 21, id="drawn by the main prompt"),
        pytest.param("one", None, 22, id="never drawn"),
    ],
)
def test_builtin_pager_leaves_room_for_a_toolbar_which_is_not_drawn_yet(toolbar_text, drawn_rows, room) -> None:
    """Output is paged if the toolbar would push its first rows off the screen once it is drawn.

    prompt-toolkit leaves the toolbar out until the terminal has reported where its cursor is, and a
    command can page its output before that. The toolbar measures no rows then. It is about to take
    the rows it took when it was last drawn, or a row at least if it never was, and what is written
    above it scrolls up by as many.
    """
    app = Cmd(allow_cli_args=False)
    output = Terminal()
    app.stdout = output

    with create_pipe_input() as pipe:
        app.main_session = PromptSession(
            input=pipe,
            output=CprOutput(output),
            bottom_toolbar=toolbar_text,
            refresh_interval=0.01,
        )
        ui = app.main_session.app
        if drawn_rows is not None:
            # What the main prompt leaves behind after drawing the toolbar.
            window = app.main_session.layout.container.children[-1].content
            window.render_info = SimpleNamespace(window_height=drawn_rows)
        paged = []

        def close(_) -> None:
            if ui.full_screen:
                paged.append(True)
                send_keys(app, pipe, "q")

        ui.after_render += close
        with app._command_toolbar_context():
            toolbar = app._command_toolbar
            assert not ui.renderer.height_is_known
            assert toolbar.toolbar.preferred_height(80, 24).preferred == 0
            # The terminal has 24 rows. The first line is given one more to wrap onto, since it may continue a line
            # which earlier output left unfinished.
            assert toolbar.page("fits\n" * room, chop=False) is True
            assert not paged
            assert toolbar.page("line\n" * (room + 1), chop=False) is True
            assert paged

    # What fits is written to the terminal, once it has had long enough to say where its cursor is.
    assert output.getvalue().count("fits") == room


class LegacyConsoleOutput(CursorOutput):
    """Report a size the way prompt-toolkit's Windows outputs do, one column short of the console's.

    Like prompt-toolkit's Win32Output, which a legacy console gets, it has no vt100 output.
    """

    def __init__(self, stream: Terminal) -> None:
        super().__init__(stream)
        self.size = Size(rows=24, columns=79)

    def get_win32_screen_buffer_info(self) -> SimpleNamespace:
        return SimpleNamespace(dwSize=SimpleNamespace(X=80, Y=24), dwCursorPosition=SimpleNamespace(X=0, Y=0))


class WindowsConsoleOutput(LegacyConsoleOutput):
    """A console which understands escape sequences, as prompt-toolkit's Windows10_Output writes to."""

    def __init__(self, stream: Terminal) -> None:
        super().__init__(stream)
        self.vt100_output = self


@pytest.mark.parametrize(
    ("width", "rows"),
    [
        pytest.param(80, 1, id="a line as wide as the console"),
        pytest.param(159, 2, id="a line one column short of two rows"),
        pytest.param(160, 2, id="a line which fills two rows"),
        pytest.param(161, 3, id="a line which reaches a third row"),
    ],
)
def test_stdout_proxy_counts_rows_by_the_width_a_windows_console_wraps_at(width, rows) -> None:
    """A line which fills the last column of a Windows console is continued from its own row.

    prompt-toolkit reports such a console as one column narrower than the width it wraps at.
    Counting rows by that size went up one row too many, and wrote over the line above.
    """
    stream = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=WindowsConsoleOutput(stream)):
        proxy = command_toolbar._ContextStdoutProxy()
        try:
            proxy._write_and_flush(None, "x" * width)
            proxy._write_and_flush(None, "END\n")
        finally:
            proxy.close()

    assert stream.getvalue() == "x" * width + f"\r\n<up {rows}>" + "x" * width + "END\n"


@pytest.mark.parametrize(
    ("width", "rows"),
    [
        pytest.param(79, 1, id="a line one column short of the console's width"),
        pytest.param(80, 2, id="a line as wide as the console has already wrapped"),
        pytest.param(81, 2, id="a line which reaches a second row"),
        pytest.param(159, 2, id="a line one column short of two rows"),
        pytest.param(160, 3, id="a line which fills two rows has already wrapped"),
    ],
)
def test_stdout_proxy_counts_the_row_a_legacy_windows_console_has_wrapped_to(width, rows) -> None:
    """A legacy console moves to the next row as soon as a row is full, not at the next character.

    Ending a line which exactly fills its rows therefore leaves the cursor a row lower than
    on a terminal which waits. Going up one row too few wrote the line again a row below
    itself, which showed its last row twice.
    """
    stream = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=LegacyConsoleOutput(stream)):
        proxy = command_toolbar._ContextStdoutProxy()
        try:
            proxy._write_and_flush(None, "x" * width)
            proxy._write_and_flush(None, "END\n")
        finally:
            proxy.close()

    assert stream.getvalue() == "x" * width + f"\r\n<up {rows}>" + "x" * width + "END\n"


@pytest.mark.parametrize("flushed", [True, False])
def test_command_toolbar_keeps_an_unfinished_line(toolbar_app, flushed) -> None:
    """An unfinished line is continued by later output, and ended when the toolbar stops."""
    app, _, output = toolbar_app
    terminal = CursorOutput(output)
    app.main_session.app.output = terminal
    with app._command_toolbar_context():
        proxy = app._command_toolbar._proxy
        app.stdout.write("Working...")
        if flushed:
            app.stdout.flush()
            # Let the display print this much before any more is written.
            deadline = time.monotonic() + 2
            while "Working..." not in output.getvalue() and time.monotonic() < deadline:
                time.sleep(0.01)
        app.stdout.write(" finished\n")
        app.stdout.write("last line")
    assert proxy.closed

    text = output.getvalue()
    if flushed:
        assert "Working...\r\n" in text
        assert "<up 1>Working... finished\n" in text
    else:
        assert "Working... finished\n" in text
    # The prompt which follows starts on a row of its own.
    assert "last line\r\n" in text


class CprOutput(RecordingOutput):
    """A terminal that asks for cursor position reports and never answers them."""

    def get_rows_below_cursor_position(self) -> int:
        raise NotImplementedError

    @property
    def responds_to_cpr(self) -> bool:
        return True


@pytest.fixture
def short_cursor_report_wait(monkeypatch) -> None:
    """Wait less than the second prompt-toolkit does for a terminal which never reports where its cursor is."""
    wait = Renderer.wait_for_cpr_responses
    monkeypatch.setattr(Renderer, "wait_for_cpr_responses", lambda renderer: wait(renderer, timeout=0.05))


@pytest.mark.usefixtures("short_cursor_report_wait")
def test_command_toolbar_flushes_writes_waiting_on_cursor_reports() -> None:
    app = Cmd(allow_cli_args=False)
    output = Terminal()
    app.stdout = output

    with create_pipe_input() as pipe:
        app.main_session = PromptSession(
            input=pipe,
            output=CprOutput(output),
            bottom_toolbar="STATUS",
            refresh_interval=0.01,
        )
        # Terminal writes wait for a pending cursor position report, so stopping the
        # display must not cancel them out from under the text.
        with app._command_toolbar_context():
            app.poutput("last words")

    assert "last words\n" in output.getvalue()


@pytest.mark.usefixtures("short_cursor_report_wait")
def test_command_toolbar_remembers_the_rows_its_toolbar_took_before_it_is_drawn_again() -> None:
    """A command's first output can arrive before the toolbar has been drawn for that command.

    Each run of the application forgets what it drew, and prompt-toolkit leaves the toolbar
    out until the terminal has reported where its cursor is. Until then the toolbar counts
    for the rows the main prompt drew it with, which are the rows it is about to take again.
    """
    app = Cmd(allow_cli_args=False)
    output = Terminal()
    app.stdout = output

    with create_pipe_input() as pipe:
        app.main_session = PromptSession(
            input=pipe,
            output=CprOutput(output),
            bottom_toolbar="one\ntwo",
            refresh_interval=0.01,
        )
        window = app.main_session.layout.container.children[-1].content
        # What the main prompt leaves behind after drawing a toolbar of two rows.
        window.render_info = SimpleNamespace(window_height=2)
        with app._command_toolbar_context():
            assert window.render_info is None
            assert app._command_toolbar._toolbar_rows() == 2
            assert app._command_toolbar._proxy._toolbar_rows() == 2


def test_command_toolbar_suspension_waits_for_in_flight_writes(toolbar_app, monkeypatch) -> None:
    app, _, output = toolbar_app
    writing = threading.Event()
    observed = ContendedLock()
    original_init = command_toolbar.CommandToolbar.__init__

    def init(display, *args, **kwargs):
        original_init(display, *args, **kwargs)
        display._lock = observed

    monkeypatch.setattr(command_toolbar.CommandToolbar, "__init__", init)

    with app._command_toolbar_context():
        proxy = app._command_toolbar._proxy
        proxy_write = proxy.write

        def slow_write(data: str) -> int:
            # Do not finish the write until suspension actually tries to take its lock.
            writing.set()
            assert observed.contended.wait(5), "pause did not wait for the writer"
            return proxy_write(data)

        proxy.write = slow_write
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(app.poutput, "in flight")
            assert writing.wait(5)
            with app.suspend_bottom_toolbar():
                pass
            pending.result(timeout=5)

    assert "in flight\n" in output.getvalue()


class TitleTerminal(Vt100_Output):
    """A VT100 terminal which records the thread that wrote each window title."""

    def __init__(self, stream: Terminal) -> None:
        super().__init__(stream, lambda: Size(rows=24, columns=80), enable_cpr=False)
        self.title_threads: dict[str, threading.Thread] = {}
        self.title_written = threading.Event()

    def set_title(self, title: str) -> None:
        self.title_threads[title] = threading.current_thread()
        self.title_written.set()
        super().set_title(title)


@pytest.fixture
def title_toolbar_app():
    # A real VT100 output, since window titles skip a DummyOutput in favor of the app's own stdout.
    stream = Terminal()
    with create_pipe_input() as pipe:
        terminal = TitleTerminal(stream)
        with create_app_session(input=pipe, output=terminal):
            app = Cmd(allow_cli_args=False)
            app.stdout = stream
            app.main_session = PromptSession(input=pipe, output=terminal, bottom_toolbar="STATUS", refresh_interval=0.01)
            yield app, terminal, stream


def test_command_toolbar_writes_window_titles_on_its_display_thread(title_toolbar_app) -> None:
    app, terminal, stream = title_toolbar_app
    with app._command_toolbar_context():
        display_thread = app._command_toolbar._thread
        app.set_window_title("Working")
        # Wait while the display is running, so its loop has the chance to write the title.
        assert terminal.title_written.wait(2)

    # Written by the display, which renders the toolbar to the same terminal, rather than by the command.
    assert terminal.title_threads["Working"] is display_thread
    assert "\x1b]2;Working\x07" in stream.getvalue()


def test_command_toolbar_writes_a_queued_title_when_its_display_stops(title_toolbar_app, monkeypatch) -> None:
    app, terminal, stream = title_toolbar_app
    dropped = []
    with app._command_toolbar_context():
        loop = app._command_toolbar.app.loop
        schedule = loop.call_soon_threadsafe

        # Simulate the display stopping before its loop runs the title callback.
        def drop_title_callback(callback, *args, **kwargs):
            if getattr(callback, "__func__", None) is Cmd._flush_pending_window_title_quietly:
                dropped.append(callback)
                return None
            return schedule(callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_soon_threadsafe", drop_title_callback)
        app.set_window_title("Queued")
        assert "Queued" not in terminal.title_threads

    assert len(dropped) == 1
    # Stopping the display wrote the title once the display could no longer render.
    assert terminal.title_threads["Queued"] is threading.main_thread()
    assert stream.getvalue().endswith("\x1b]2;Queued\x07")
    assert app._pending_window_title is None
    assert app._window_title_callback_loop is None


def test_command_toolbar_typeahead(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    received = threading.Event()
    with app._command_toolbar_context():
        toolbar = app._command_toolbar

        def key_processed(_):
            if len(toolbar._keys) == len("next\n"):
                received.set()

        toolbar.app.key_processor.after_key_press += key_processed
        pipe.send_text("next\n")
        assert received.wait(2)

    assert app._read_raw_input("Next: ", app.main_session) == "next"


def test_command_toolbar_typeahead_preserves_pending_input_order(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    exiting = threading.Event()
    with app._command_toolbar_context():
        toolbar = app._command_toolbar

        def exit_after_first_key(_):
            # Leave the remaining keys in prompt-toolkit's queue, as happens when
            # input arrives just as a command finishes.
            toolbar.app.exit()
            exiting.set()

        toolbar.app.key_processor.after_key_press += exit_after_first_key
        pipe.send_text("ab\n")
        assert exiting.wait(2)
        toolbar._thread.join(timeout=2)
        assert not toolbar._thread.is_alive()
        toolbar.app.key_processor.after_key_press -= exit_after_first_key

    assert app._read_raw_input("Next: ", app.main_session) == "ab"


@pytest.mark.parametrize("exception", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_command_toolbar_cleanup_on_exception(toolbar_app, exception) -> None:
    app, _, output = toolbar_app
    threads = []

    def run_command():
        with app._command_toolbar_context():
            threads.append(app._command_toolbar._thread)
            raise exception

    with pytest.raises(exception):
        run_command()
    assert len(threads) == 1
    assert not threads[0].is_alive()
    assert app.stdout is output
    assert app._command_toolbar is None


def test_command_toolbar_recovers_from_stop_failure(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    bindings = app.main_session.app.key_bindings

    context = app._command_toolbar_context()
    context.__enter__()
    toolbar = app._command_toolbar
    real_stop = toolbar.stop

    def failing_stop() -> None:
        # Tear down for real, then fail the way a broken stream close would.
        real_stop()
        raise RuntimeError("broken stop")

    toolbar.stop = failing_stop
    with pytest.raises(RuntimeError, match="broken stop"):
        context.__exit__(None, None, None)

    # A later command still gets a toolbar instead of being locked out by the dead one.
    assert app._command_toolbar is None
    assert app.main_session.app.layout is app.main_session.layout
    assert app.main_session.app.key_bindings is bindings
    with app._command_toolbar_context():
        assert app._command_toolbar is not None
        assert app._command_toolbar is not toolbar
    assert app._command_toolbar is None
    assert app._read_raw_input("Next: ", app.main_session, pre_run=lambda: pipe.send_text("recovered\n")) == "recovered"


def test_command_toolbar_exit_after_result_is_set(toolbar_app) -> None:
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar

        def already_exiting():
            toolbar.app.exit()
            # The result is set before run_async() has finished its cleanup.
            assert toolbar.app.is_running
            toolbar._exit()

        toolbar._call_in_ui(already_exiting)
    assert app.main_session.app.layout is app.main_session.layout


def test_command_toolbar_ui_call_propagates_failures(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app

    def fail(exception: BaseException) -> None:
        raise exception

    with app._command_toolbar_context():
        toolbar = app._command_toolbar

        # A UI callback runs on the display's loop, so its failure has to be carried
        # back to the command thread rather than reaching the loop's error handler.
        with pytest.raises(ValueError, match="broken ui call"):
            toolbar._call_in_ui(lambda: fail(ValueError("broken ui call")))

        # A TimeoutError raised by the callback does not say that the call itself timed out.
        with pytest.raises(TimeoutError, match="slow ui call"):
            toolbar._call_in_ui(lambda: fail(TimeoutError("slow ui call")))

        # A callback that outlives the poll interval keeps waiting instead of giving up.
        assert toolbar._call_in_ui(lambda: time.sleep(0.11) or "finished") == "finished"


def test_command_toolbar_ui_call_after_display_stopped(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        pipe.close()
        toolbar._thread.join(timeout=2)
        assert not toolbar._thread.is_alive()

        # There is no loop left to run UI work on, so asking must fail rather than
        # queue a callback onto a closed loop.
        assert toolbar.app.loop is None
        with pytest.raises(RuntimeError, match="Toolbar is not running"):
            toolbar._call_in_ui(lambda: None)


def test_command_toolbar_ui_call_reports_display_failure(toolbar_app, capsys) -> None:
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        loop = toolbar.app.loop
        schedule = loop.call_soon_threadsafe
        failed = threading.Event()

        def die(*args, **kwargs):
            # The display dies instead of running the queued callback, so the call
            # the command is waiting for is never answered. Only drop that one request,
            # made here on the command thread. asyncio uses call_soon_threadsafe from
            # its own threads, and on Windows the default executor's join is reported
            # through it while asyncio.run() shuts the loop down. Swallowing that
            # report strands the toolbar thread for 300 seconds, or forever before
            # Python 3.12, where shutdown_default_executor() has no timeout.
            if not failed.is_set() and threading.current_thread() is threading.main_thread():
                failed.set()
                schedule(lambda: toolbar.app.exit(exception=ValueError("broken display")))
                return None
            return schedule(*args, **kwargs)

        with (
            mock.patch.object(loop, "call_soon_threadsafe", side_effect=die),
            pytest.raises(ValueError, match="broken display"),
        ):
            toolbar._call_in_ui(lambda: None)

    assert "broken display" in capsys.readouterr().err


def test_command_toolbar_failure_after_startup_is_reported(toolbar_app, capsys) -> None:
    app, _, output = toolbar_app

    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        # Stop the display the way an unhandled error in its own thread would, after
        # _resume() has already returned and can no longer raise for the command.
        toolbar.app.loop.call_soon_threadsafe(lambda: toolbar.app.exit(exception=ValueError("broken display")))
        toolbar._thread.join(timeout=2)
        assert not toolbar._thread.is_alive()

        # Output must still reach the terminal rather than a proxy nothing is draining.
        assert all(stream.proxy is None for stream in toolbar._streams)
        app.poutput("after failure")

    assert "broken display" in capsys.readouterr().err
    assert "after failure\n" in output.getvalue()


def test_command_toolbar_stops_once_after_a_callback_error(toolbar_app, capsys) -> None:
    """An error from the toolbar callback ends the display instead of being logged at every redraw."""
    app, _, output = toolbar_app
    broken = threading.Event()
    failures = []

    def toolbar():
        if broken.is_set():
            failures.append(None)
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar
    with app._command_toolbar_context():
        display = app._command_toolbar
        thread = display._thread
        broken.set()
        thread.join(timeout=2)
        assert not thread.is_alive()

        # Output must still reach the terminal rather than a proxy nothing is draining.
        assert all(stream.proxy is None for stream in display._streams)
        app.poutput("after failure")

        # A display which failed is not restarted, so a later pause neither calls the
        # callback again nor repeats the report.
        seen = len(failures)
        with app.suspend_bottom_toolbar():
            pass
        assert display._thread is None
        assert not display.is_active
        assert len(failures) == seen

    err = capsys.readouterr().err
    assert err.count("Bottom toolbar stopped after an error") == 1
    assert "broken toolbar" in err
    assert "Traceback" not in err
    assert "after failure\n" in output.getvalue()
    assert app.main_session.app.layout is app.main_session.layout

    # The next command starts a display of its own.
    broken.clear()
    with app._command_toolbar_context():
        assert app._command_toolbar.is_active


def test_command_toolbar_reports_the_error_which_stopped_it(toolbar_app, capsys) -> None:
    """Stopping draws a last frame. A failure there must not replace the error which caused the stop."""
    app, _, _ = toolbar_app
    frames = []

    def fail(ui):
        frames.append(None)
        raise ValueError(f"error {len(frames)}")

    with app._command_toolbar_context():
        display = app._command_toolbar
        thread = display._thread
        display.app.after_render += fail
        try:
            thread.join(timeout=2)
            assert not thread.is_alive()
        finally:
            display.app.after_render -= fail

    err = capsys.readouterr().err
    assert len(frames) == 2
    assert "ValueError('error 1')" in err
    assert "error 2" not in err


def test_command_toolbar_reports_a_loop_error_without_an_exception(toolbar_app, capsys) -> None:
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        display = app._command_toolbar
        thread = display._thread
        loop = display.app.loop
        loop.call_soon_threadsafe(loop.call_exception_handler, {"message": "loop misbehaved"})
        thread.join(timeout=2)
        assert not thread.is_alive()

    assert "loop misbehaved" in capsys.readouterr().err


def test_command_toolbar_failing_to_resume_does_not_fail_the_command(toolbar_app, capsys) -> None:
    """A display which cannot come back after a pause is reported, not raised into the command."""
    app, _, output = toolbar_app
    broken = threading.Event()

    def toolbar():
        if broken.is_set():
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar
    with app._command_toolbar_context():
        display = app._command_toolbar
        with app.suspend_bottom_toolbar():
            broken.set()
        assert not display.is_active
        app.poutput("after failure")

        # Command finalization pauses the display as well, at the end of every command.
        assert app._run_cmdfinalization_hooks(False, None) is False

    err = capsys.readouterr().err
    assert err.count("Bottom toolbar stopped after an error") == 1
    assert "broken toolbar" in err
    assert "after failure\n" in output.getvalue()
    assert app.main_session.app.layout is app.main_session.layout
    assert app.stdout is output
    assert app._command_toolbar is None


def test_command_toolbar_input_eof_is_not_reported(toolbar_app, capsys) -> None:
    app, pipe, output = toolbar_app

    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        # Losing the terminal's input ends the display with EOFError. That is an
        # ordinary shutdown, not a failure the running command should hear about.
        pipe.close()
        toolbar._thread.join(timeout=2)
        assert not toolbar._thread.is_alive()
        assert toolbar._error is None

        # Output must still reach the terminal rather than a proxy nothing is draining.
        assert all(stream.proxy is None for stream in toolbar._streams)
        app.poutput("after eof")

    assert capsys.readouterr().err == ""
    assert "after eof\n" in output.getvalue()
    assert app.stdout is output
    assert app._command_toolbar is None


def test_command_toolbar_startup_failure_still_runs_the_command(toolbar_app, capsys) -> None:
    app, _, output = toolbar_app

    def broken_toolbar():
        raise ValueError("broken toolbar")

    app.main_session.bottom_toolbar = broken_toolbar
    ran = []
    # The toolbar is cosmetic. A display that cannot start must not take the command
    # with it, and must not escape cmdloop() and leave signal handlers installed.
    with app._command_toolbar_context():
        ran.append(True)
        app.poutput("command output")

    assert ran == [True]
    assert "broken toolbar" in capsys.readouterr().err
    assert "command output\n" in output.getvalue()
    assert app.stdout is output
    assert app._command_toolbar is None


def test_command_toolbar_is_not_retried_after_a_startup_failure(toolbar_app, capsys, monkeypatch) -> None:
    app, _, _ = toolbar_app

    def broken_toolbar():
        raise ValueError("broken toolbar")

    app.main_session.bottom_toolbar = broken_toolbar
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    with app._command_toolbar_context(), mock.patch("subprocess.Popen") as external:
        app.ppaged(LONG_OUTPUT)
    external.assert_called_once()
    assert capsys.readouterr().err.count("broken toolbar") == 1

    # Without this, every later command repeats the same failure and the same message.
    app.main_session.bottom_toolbar = "STATUS"
    with mock.patch("cmd2.command_toolbar.CommandToolbar") as toolbar, app._command_toolbar_context():
        toolbar.assert_not_called()
    assert capsys.readouterr().err == ""


def test_cmdloop_restores_signal_handlers_when_the_loop_fails(toolbar_app, monkeypatch) -> None:
    import signal

    app, _, _ = toolbar_app
    original = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(app, "_cmdloop", mock.Mock(side_effect=RuntimeError("loop failed")))

    with pytest.raises(RuntimeError, match="loop failed"):
        app.cmdloop()

    # cmd2's handlers must not outlive the loop in the host process.
    assert signal.getsignal(signal.SIGINT) is original


@pytest.mark.parametrize("enabled", [False, True])
def test_command_toolbar_headless(enabled) -> None:
    app = Cmd(allow_cli_args=False, bottom_toolbar_mode=ToolbarMode.AUTO if enabled else ToolbarMode.OFF)
    with mock.patch("cmd2.command_toolbar.CommandToolbar") as toolbar, app._command_toolbar_context():
        toolbar.assert_not_called()


def test_cmdloop_runs_commands_with_toolbar(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app
    monkeypatch.setattr(app, "_read_command_line", lambda _: "quit")
    commands = []

    def command(line, **kwargs):
        assert threading.current_thread() is threading.main_thread()
        assert app._command_toolbar.app.is_running
        commands.append(line)
        return line == "quit"

    app._startup_commands = ["startup"]
    monkeypatch.setattr(app, "onecmd_plus_hooks", command)
    app._cmdloop()
    assert commands == ["startup", "quit"]


@pytest.mark.parametrize(
    ("layout", "message"),
    [
        (Layout(Window()), "Unsupported PromptSession layout"),
        (Layout(HSplit([Window()])), "Cannot locate PromptSession bottom toolbar"),
    ],
)
def test_command_toolbar_requires_the_prompt_toolbar(toolbar_app, capsys, layout, message) -> None:
    app, _, output = toolbar_app
    # The display reuses the prompt's own toolbar container. If a future prompt-toolkit
    # release moves it, say so and keep running without a toolbar.
    with mock.patch.object(app.main_session, "layout", layout), app._command_toolbar_context():
        app.poutput("command output")
    assert message in capsys.readouterr().err
    assert app._command_toolbar is None
    assert "command output\n" in output.getvalue()
    assert app.stdout is output


def test_command_toolbar_reuses_prompt_application(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    session = app.main_session
    layout, bindings, erase = session.app.layout, session.app.key_bindings, session.app.erase_when_done
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        assert toolbar.app is session.app
        assert toolbar.toolbar is session.layout.container.children[-1]
        with app.suspend_bottom_toolbar():
            assert session.app.layout is layout
            assert session.app.key_bindings is bindings
            assert session.app.erase_when_done is erase
        assert session.app.layout is toolbar._layout
    assert session.app.layout is layout
    assert session.app.key_bindings is bindings
    assert session.app.erase_when_done is erase
    assert app._read_raw_input("Next: ", session, pre_run=lambda: pipe.send_text("answer\n")) == "answer"


@pytest.mark.parametrize("quit_key", ["q", "\x03"])
def test_builtin_pager_keeps_toolbar_live(toolbar_app, monkeypatch, quit_key) -> None:
    app, pipe, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    entered, refreshed, moved, found, returned = (threading.Event() for _ in range(5))
    state = ["BEFORE"]

    def toolbar_text():
        assert threading.current_thread() is not threading.main_thread()
        if app.main_session.app.full_screen and state[0] == "AFTER":
            refreshed.set()
        return state[0]

    app.main_session.bottom_toolbar = toolbar_text
    prompt_layout = app.main_session.app.layout

    def observe(ui):
        if not ui.full_screen:
            return
        assert ui.layout.container.children[-1] is app._command_toolbar.toolbar
        entered.set()
        row = ui.layout.current_buffer.document.cursor_position_row
        if row > 0:
            moved.set()
        if row == 80:
            found.set()

    def interact():
        try:
            assert wait_for_pager(entered, returned.is_set)
            state[0] = "AFTER"
            assert refreshed.wait(2)
            # From the application's thread, not this one: these keys are sent while it is
            # running, and it flushes the pipe's parser half a second after each of them.
            send_keys(app, pipe, " ")
            assert moved.wait(2)
            send_keys(app, pipe, "/row 080\n")
            assert found.wait(2)
        finally:
            send_keys(app, pipe, quit_key)

    app.main_session.app.after_render += observe
    with mock.patch("subprocess.Popen") as external, ThreadPoolExecutor() as executor:
        interaction = executor.submit(interact)
        with app._command_toolbar_context():
            thread = app._command_toolbar._thread
            try:
                app.ppaged("\n".join(f"row {i:03d}" for i in range(100)))
            finally:
                returned.set()
            assert app._command_toolbar._thread is thread
            assert app._command_toolbar.is_active
            assert not app.main_session.app.full_screen
            assert not app.main_session.app.renderer.full_screen
        interaction.result(timeout=2)
        external.assert_not_called()
    assert app.main_session.app.layout is prompt_layout
    assert refreshed.is_set()
    assert get_typeahead(pipe) == []


def test_builtin_pager_short_output(toolbar_app, monkeypatch) -> None:
    app, _, output = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
        app.ppaged("short output")
        assert app._command_toolbar.is_active
        external.assert_not_called()
    assert "short output\n" in output.getvalue()


def test_builtin_pager_short_output_builds_no_pager(toolbar_app, monkeypatch) -> None:
    app, _, output = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    # Output that fits is written directly, so none of the pager's widgets are needed.
    with mock.patch("cmd2.command_toolbar.Pager") as pager, app._command_toolbar_context():
        app.ppaged("short output")
        pager.assert_not_called()
    assert "short output\n" in output.getvalue()


@pytest.mark.parametrize("use", ["command loop", "command toolbar", "pager"])
def test_application_which_has_been_used_is_freed(monkeypatch, use) -> None:
    """Nothing which lives as long as the process keeps an application which has prompted, shown its toolbar, or paged."""
    monkeypatch.setenv("TERM", "xterm")

    def make_and_use() -> weakref.ref[Cmd]:
        app = Cmd(allow_cli_args=False)
        output = Terminal()
        app.stdout = output
        app.stdin = Terminal()
        app.use_builtin_pager = True
        paged: list[bool] = []

        def close_pager(ui: object) -> None:
            if app.main_session.app.full_screen and not paged:
                paged.append(True)
                send_keys(app, pipe, "q")

        with create_pipe_input() as pipe:
            terminal = RecordingOutput(output)
            with create_app_session(input=pipe, output=terminal):
                app.main_session = PromptSession(input=pipe, output=terminal, bottom_toolbar="STATUS", refresh_interval=0.01)
                app.main_session.app.ttimeoutlen = 0.01
                if use == "command loop":
                    pipe.send_text("help\rquit\r")
                    app.cmdloop()
                    assert [item.statement.command for item in app.history] == ["help", "quit"]
                elif use == "command toolbar":
                    with app._command_toolbar_context():
                        app.onecmd_plus_hooks("help")
                    assert "STATUS" in output.getvalue()
                else:
                    app.main_session.app.after_render += close_pager
                    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
                        app.ppaged("\n".join(f"row {number:03d}" for number in range(100)))
                    external.assert_not_called()
                    assert paged
        return weakref.ref(app)

    freed = make_and_use()
    gc.collect()
    assert freed() is None


def full_width_table(rows: int) -> Table:
    """Return a table which Rich makes as wide as it is given room for."""
    table = Table("row", "text", expand=True)
    for number in range(rows):
        table.add_row(str(number), "x" * 20)
    return table


# What Rich takes the width of the terminal to be, and what prompt-toolkit does.
TERMINAL_WIDTHS = pytest.mark.parametrize(
    ("legacy", "rich_columns", "pager_columns"),
    [
        pytest.param(False, 80, 80, id="a terminal"),
        # prompt-toolkit keeps out of the last column of a Windows console.
        pytest.param(False, 120, 119, id="a Windows console"),
        # So does Rich, in a console it takes to be a legacy one.
        pytest.param(True, 120, 119, id="a legacy Windows console"),
    ],
)


def page_full_width_table(app, monkeypatch, *, legacy: bool, rich_columns: int, pager_columns: int) -> None:
    """Set up an application to page a table in a terminal of some width."""
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", str(rich_columns))
    monkeypatch.setattr("rich.console.detect_legacy_windows", lambda: legacy)
    app.main_session.output.size = Size(rows=24, columns=pager_columns)


@TERMINAL_WIDTHS
@pytest.mark.parametrize("chop", [False, True])
def test_builtin_pager_is_given_output_rendered_for_the_columns_it_shows(
    toolbar_app, monkeypatch, chop, legacy, rich_columns, pager_columns
) -> None:
    """Output which Rich makes as wide as the terminal is made as wide as the pager shows on a row.

    That is a column less than the pager's window, which on Windows is itself a column less than the console.
    A table rendered for the terminal's width had an empty row after each of its rows, or its right-hand border
    on a row of its own.
    """
    app, _, _ = toolbar_app
    page_full_width_table(app, monkeypatch, legacy=legacy, rich_columns=rich_columns, pager_columns=pager_columns)
    with mock.patch.object(command_toolbar.CommandToolbar, "page") as page, app._command_toolbar_context():
        app.ppaged(full_width_table(100), chop=chop)
    page.assert_called_once()
    lines = su.strip_style(page.call_args.args[0]).splitlines()
    assert len(lines) > 100
    assert {su.str_width(line) for line in lines} == {pager_columns - 1}


@TERMINAL_WIDTHS
@pytest.mark.parametrize("chop", [False, True])
def test_builtin_pager_writes_full_width_output_which_fits(
    toolbar_app, monkeypatch, chop, legacy, rich_columns, pager_columns
) -> None:
    """A few rows as wide as the terminal need no pager, chopped or not.

    Chopped lines are paged when one of them is wider than the pager's window, and a table rendered for the
    width of a Windows console was.
    """
    app, _, output = toolbar_app
    page_full_width_table(app, monkeypatch, legacy=legacy, rich_columns=rich_columns, pager_columns=pager_columns)
    with mock.patch("cmd2.command_toolbar.Pager") as pager, app._command_toolbar_context():
        app.ppaged(full_width_table(3), chop=chop)
        pager.assert_not_called()
    written = [line for line in su.strip_style(output.getvalue()).splitlines() if "xxx" in line]
    assert [su.str_width(line) for line in written] == [pager_columns - 1] * 3


def test_builtin_pager_renders_no_wider_than_the_caller_asks(toolbar_app, monkeypatch) -> None:
    """A width given to Rich is kept when the pager shows that many columns, and not given twice."""
    app, _, _ = toolbar_app
    page_full_width_table(app, monkeypatch, legacy=False, rich_columns=80, pager_columns=80)
    with mock.patch.object(command_toolbar.CommandToolbar, "page") as page, app._command_toolbar_context():
        app.ppaged(full_width_table(100), rich_print_kwargs={"width": 40})
        app.ppaged(full_width_table(100), rich_print_kwargs={"width": 200})
    narrow, wide = (su.strip_style(call.args[0]).splitlines() for call in page.call_args_list)
    assert {su.str_width(line) for line in narrow} == {40}
    assert {su.str_width(line) for line in wide} == {79}


def test_external_pager_is_given_output_rendered_for_the_terminal(toolbar_app, monkeypatch) -> None:
    """Only the built-in pager needs a column of its window. An external one is given the terminal's width."""
    app, _, _ = toolbar_app
    page_full_width_table(app, monkeypatch, legacy=False, rich_columns=80, pager_columns=80)
    app.use_builtin_pager = False
    # Not Windows' more, which is not given text like the table's borders.
    app.pager = "less"
    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
        app.ppaged(full_width_table(100))
    (paged,) = external.return_value.communicate.call_args.args
    assert {su.str_width(line) for line in su.strip_style(paged.decode()).splitlines()} == {80}


class EscapeBlindOutput(RecordingOutput):
    """prompt-toolkit's Win32Output, as far as it can be told apart: a Windows console output with no vt100 output."""

    def get_win32_screen_buffer_info(self) -> SimpleNamespace:
        return SimpleNamespace(
            dwSize=SimpleNamespace(X=self.size.columns + 1, Y=self.size.rows), dwCursorPosition=SimpleNamespace(X=0, Y=0)
        )


class EscapeAwareOutput(EscapeBlindOutput):
    """prompt-toolkit's Windows10_Output, which writes escape sequences through a vt100 output."""

    def __init__(self, stream: Terminal) -> None:
        super().__init__(stream)
        self.vt100_output = self


STYLED = "\x1b[31mred\x1b[0m and \x1b[1mbold\x1b[0m\n"


@pytest.mark.parametrize(
    ("output_class", "written"),
    [
        pytest.param(RecordingOutput, STYLED, id="a terminal"),
        pytest.param(EscapeAwareOutput, STYLED, id="a Windows console"),
        pytest.param(EscapeBlindOutput, "red and bold\n", id="a legacy Windows console"),
    ],
)
def test_builtin_pager_writes_output_which_fits_as_the_terminal_can_show_it(output_class, written) -> None:
    """Output which fits is not drawn by the pager. It is written to the terminal, which has to understand it.

    A legacy Windows console shows an escape sequence as text. The pager draws styles there without them, but
    what it writes instead of paging had them in it.
    """
    stream = Terminal()
    with create_pipe_input() as pipe:
        terminal = output_class(stream)
        with create_app_session(input=pipe, output=terminal):
            app = Cmd(allow_cli_args=False)
            app.stdout = stream
            app.main_session = PromptSession(input=pipe, output=terminal, bottom_toolbar="STATUS", refresh_interval=0.01)
            with mock.patch("cmd2.command_toolbar.Pager") as pager, app._command_toolbar_context():
                assert app._command_toolbar.page(STYLED, chop=False) is True
                pager.assert_not_called()
    lines = [line for line in stream.getvalue().splitlines(keepends=True) if "bold" in line]
    assert lines == [written]


def test_builtin_pager_is_the_default_with_a_toolbar_and_on_windows() -> None:
    """The external pager of Windows always wraps, and can lose text which is not ASCII, so the built-in one is used there."""
    assert Cmd(allow_cli_args=False, bottom_toolbar_mode=ToolbarMode.AUTO).use_builtin_pager is True
    assert Cmd(allow_cli_args=False).use_builtin_pager is sys.platform.startswith("win")


def shows_pager(ui) -> bool:
    """Whether an application's last frame showed a pager, which has the focus on its text.

    A display started for the pager is drawn full-screen before the pager opens and after it closes as well.
    """
    return ui.full_screen and isinstance(ui.layout.current_control, BufferControl)


def page_alone(app, pipe, monkeypatch, *objects, keys="q", **kwargs) -> list[bool]:
    """Call ppaged() where no toolbar is displayed, and type keys once the built-in pager has opened.

    :return: for each frame the pager drew, whether the display it drew on was the application's toolbar display then
    """
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    frames = []

    def observe(ui):
        if shows_pager(ui):
            if not frames:
                send_keys(app, pipe, keys)
            frames.append(app._command_toolbar is not None and app._command_toolbar.app is ui)

    app.main_session.app.after_render += observe
    try:
        app.ppaged(*objects, **kwargs)
    finally:
        app.main_session.app.after_render -= observe
    return frames


LONG_OUTPUT = "\n".join(f"row {number:03d}" for number in range(100))


@pytest.mark.parametrize("quit_key", ["q", "\x03"])
def test_builtin_pager_pages_where_no_toolbar_is_enabled(plain_app, monkeypatch, quit_key) -> None:
    """With no toolbar to share a display with, the pager is given one for as long as it is open."""
    app, pipe, output = plain_app
    app.use_builtin_pager = True
    session = app.main_session
    before = (session.app.layout, session.app.key_bindings, session.app.erase_when_done)
    with mock.patch("subprocess.Popen") as external:
        frames = page_alone(app, pipe, monkeypatch, LONG_OUTPUT, keys=quit_key)
        external.assert_not_called()
    assert frames
    assert all(frames)
    # Nothing of the display outlives the pager.
    assert app._command_toolbar is None
    assert app.stdout is output
    assert (session.app.layout, session.app.key_bindings, session.app.erase_when_done) == before
    assert not session.app.full_screen
    assert not session.app.renderer.full_screen
    assert not session.app.is_running
    assert get_typeahead(pipe) == []
    # And it can be opened again.
    assert all(page_alone(app, pipe, monkeypatch, LONG_OUTPUT))


def test_builtin_pager_with_a_display_of_its_own_keeps_what_is_typed_after_it_closes(plain_app, monkeypatch) -> None:
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    assert page_alone(app, pipe, monkeypatch, LONG_OUTPUT, keys="qnext")
    assert [press.key for press in get_typeahead(pipe)] == list("next")


def test_builtin_pager_with_a_display_of_its_own_writes_output_which_fits(plain_app, monkeypatch) -> None:
    app, pipe, output = plain_app
    app.use_builtin_pager = True
    with mock.patch("subprocess.Popen") as external, mock.patch("cmd2.command_toolbar.Pager") as pager:
        assert page_alone(app, pipe, monkeypatch, "short output") == []
        external.assert_not_called()
        pager.assert_not_called()
    assert "short output\n" in output.getvalue()
    assert app._command_toolbar is None
    assert app.stdout is output


def test_builtin_pager_with_a_display_of_its_own_writes_output_which_fits_to_the_stream_it_is_for(
    plain_app, monkeypatch
) -> None:
    """Output which fits goes to the stream ppaged() was given it for, even if self.stdout is another one by then.

    It is written as that stream can encode it, which another stream's encoding is no guide to.
    """
    app, pipe, output = plain_app
    app.use_builtin_pager = True
    pager_size = command_toolbar.CommandToolbar.pager_size
    with io.TextIOWrapper(io.BytesIO(), encoding="ascii", newline="") as other:
        monkeypatch.setattr(other, "isatty", lambda: True)

        def replace_stdout(display):
            # As an application might from another thread, once the display is the pager's.
            app.stdout = other
            return pager_size(display)

        monkeypatch.setattr(command_toolbar.CommandToolbar, "pager_size", replace_stdout)
        assert page_alone(app, pipe, monkeypatch, "café") == []
        assert other.buffer.getvalue() == b""
    assert "café\n" in output.getvalue()


@pytest.mark.parametrize(
    ("first", "lines", "end", "paged"),
    [
        ("row", 22, "\n", False),
        ("row", 23, "\n", True),
        ("row", 23, "", False),
        ("row", 24, "", True),
        ("", 23, "\n", False),
        ("", 24, "\n", True),
    ],
)
def test_standalone_pager_leaves_room_for_the_cursor(plain_app, monkeypatch, first, lines, end, paged) -> None:
    """A final newline takes a row for the cursor. A first line which is not empty may continue one which earlier output
    left unfinished, and is given a row to wrap onto as well.
    """
    app, pipe, output = plain_app
    app.use_builtin_pager = True
    text = "\n".join([first] + ["row"] * (lines - 1))
    frames = page_alone(app, pipe, monkeypatch, text, end=end)
    assert bool(frames) is paged
    if not paged:
        assert output.getvalue() == text + end


def test_standalone_pager_preserves_an_unfinished_line(plain_app, monkeypatch) -> None:
    app, pipe, output = plain_app
    app.use_builtin_pager = True
    assert page_alone(app, pipe, monkeypatch, "first", end="") == []
    app.poutput("second")
    assert output.getvalue() == "firstsecond\n"


@pytest.mark.parametrize("app_fixture", ["plain_app", "toolbar_app"])
def test_standalone_pager_preserves_an_unfinished_line_after_resize(request, monkeypatch, app_fixture) -> None:
    """The terminal grows while a display starts for the pager. The text then fits, and waits for the display to stop.

    The display's stdout proxy would end its line otherwise.
    """
    app, pipe, output = request.getfixturevalue(app_fixture)
    app.use_builtin_pager = True
    terminal = app.main_session.output
    terminal.size = Size(rows=24, columns=30)
    start = command_toolbar.CommandToolbar.start

    def widen(display):
        start(display)
        terminal.size = Size(rows=24, columns=80)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", widen)
    text = "x" * 40
    assert page_alone(app, pipe, monkeypatch, text, chop=True, end="") == []
    app.poutput("second")
    assert output.getvalue().endswith(text + "second\n")
    assert app.stdout is output


class EmulatedTerminal(Terminal):
    """A terminal which keeps a screen, and answers a request for where its cursor is as a real one does.

    It has an alternate screen, which it puts back the screen and the cursor from as it leaves.
    """

    def __init__(self, pipe, size: Size) -> None:
        import pyte

        super().__init__()
        self.screen = pyte.Screen(size.columns, size.rows)
        # The terminal driver writes a line feed as a carriage return and a line feed.
        self.screen.set_mode(pyte.modes.LNM)
        self._stream = pyte.Stream(self.screen)
        self._pipe = pipe
        self._lock = threading.Lock()
        self._left = None

    def write(self, text: str) -> int:
        with self._lock:
            super().write(text)
            for part in re.split(r"(\x1b\[6n|\x1b\[\?1049[hl])", text):
                if part == "\x1b[6n":
                    self._pipe.send_text(f"\x1b[{self.screen.cursor.y + 1};{self.screen.cursor.x + 1}R")
                elif part == "\x1b[?1049h":
                    if self._left is None:
                        self._left = (copy.deepcopy(self.screen.buffer), copy.copy(self.screen.cursor))
                    self.screen.erase_in_display(2)
                elif part == "\x1b[?1049l":
                    if self._left is not None:
                        buffer, self.screen.cursor = self._left
                        self._left = None
                        self.screen.buffer.clear()
                        self.screen.buffer.update(buffer)
                else:
                    self._stream.feed(part)
        return len(text)


@pytest.mark.parametrize("unfinished_by", ["ppaged", "poutput"])
def test_short_output_beside_a_toolbar_leaves_the_line_it_continues_on_the_screen(monkeypatch, unfinished_by) -> None:
    """Outside the command loop, output which fits needs no display, which would draw from the start of the cursor's row.

    A display erases from there when it stops, and with it a line which earlier output left unfinished.
    """
    size = Size(rows=24, columns=80)
    with create_pipe_input() as pipe:
        terminal = EmulatedTerminal(pipe, size)
        output = Vt100_Output(terminal, lambda: size)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = terminal
            app.use_builtin_pager = True
            monkeypatch.setattr(app, "stdin", Terminal())
            monkeypatch.setenv("TERM", "xterm")
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar="STATUS")
            start = command_toolbar.CommandToolbar.start
            with mock.patch.object(command_toolbar.CommandToolbar, "start", autospec=True, side_effect=start) as started:
                getattr(app, unfinished_by)("first", end="")
                app.ppaged("second")
    # Whether a display draws the toolbar, and erases from the first column as it stops, depends on whether the
    # terminal has answered by then.
    assert output.responds_to_cpr
    started.assert_not_called()
    assert [row.rstrip() for row in terminal.screen.display[:2]] == ["firstsecond", ""]


def draw_where_the_cursor_is_known(display: command_toolbar.CommandToolbar) -> None:
    """Wait for a display to draw a frame once it knows how many rows the terminal has below the cursor."""
    drawn = threading.Event()

    def note(ui) -> None:
        if ui.renderer.height_is_known:
            drawn.set()

    display.app.after_render += note
    try:
        deadline = time.monotonic() + 5
        while not drawn.wait(0.01):
            assert time.monotonic() < deadline
            display.app.invalidate()
    finally:
        display.app.after_render -= note


@pytest.mark.parametrize("toolbar", [None, "STATUS"])
@pytest.mark.parametrize("drawn", ["before the pager opens", "after it closes"])
def test_long_output_leaves_the_line_it_continues_on_the_screen(monkeypatch, toolbar, drawn) -> None:
    """A display which starts for the pager draws on the alternate screen from its start to its stop.

    On the screen the pager was opened from, it would draw from the first column of the cursor's row once the terminal
    had said where the cursor is, and erase from there as the pager opened or the display stopped. That would take with
    it a line which earlier output left unfinished.
    """
    size = Size(rows=24, columns=80)
    with create_pipe_input() as pipe:
        terminal = EmulatedTerminal(pipe, size)
        output = Vt100_Output(terminal, lambda: size)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = terminal
            app.use_builtin_pager = True
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar=toolbar)
            start, stop = command_toolbar.CommandToolbar.start, command_toolbar.CommandToolbar.stop

            def start_and_draw(display) -> None:
                start(display)
                if drawn == "before the pager opens":
                    draw_where_the_cursor_is_known(display)

            def draw_and_stop(display) -> None:
                if drawn == "after it closes":
                    draw_where_the_cursor_is_known(display)
                stop(display)

            monkeypatch.setattr(command_toolbar.CommandToolbar, "start", start_and_draw)
            monkeypatch.setattr(command_toolbar.CommandToolbar, "stop", draw_and_stop)
            app.poutput("before")
            app.poutput("first", end="")
            assert page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
            app.poutput("second")
    assert [row.rstrip() for row in terminal.screen.display[:3]] == ["before", "firstsecond", ""]
    # The pager opens and closes on the display's screen, which is left only as the display stops.
    written = terminal.getvalue()
    assert written.count("\x1b[?1049h") == written.count("\x1b[?1049l") == 1


@contextlib.contextmanager
def toolbar_on_an_emulated_terminal(size: Size) -> Iterator[tuple[Cmd, EmulatedTerminal]]:
    """An application with a bottom toolbar on a terminal which keeps a screen, below a line which is there already."""
    with create_pipe_input() as pipe:
        terminal = EmulatedTerminal(pipe, size)
        output = Vt100_Output(terminal, lambda: size)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = terminal
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar="STATUS")
            terminal.write("before\n")
            yield app, terminal


@pytest.mark.parametrize("drawn", [True, False], ids=["toolbar drawn again", "command ends at once"])
@pytest.mark.parametrize(
    ("written", "shown", "next_row"),
    [
        pytest.param("Password:", ["Password:"], 2, id="unfinished"),
        pytest.param("x" * 30, ["x" * 30], 2, id="as wide as the terminal"),
        pytest.param("one\ntwo\nthree\nfour\nfive\nsix\nseven", ["six", "seven"], 7, id="unfinished on the last row"),
        pytest.param("done\n", ["done"], 2, id="finished"),
        pytest.param("", ["before"], 1, id="nothing"),
    ],
)
def test_line_which_another_program_leaves_unfinished_is_kept(written, shown, next_row, drawn) -> None:
    """The toolbar is drawn from the first column of the cursor's row, and erased from there as the command ends.

    That took with it what a program had written on that row, such as the output of ``!printf foo``. What follows, which
    is the next prompt here, goes on a row of its own, as it does after such output of cmd2's own.
    """
    with toolbar_on_an_emulated_terminal(Size(rows=8, columns=30)) as (app, terminal):
        with app._command_toolbar_context():
            with app.suspend_bottom_toolbar():
                terminal.write(written)
            if drawn:
                draw_where_the_cursor_is_known(app._command_toolbar)
                assert terminal.screen.display[-1].startswith("STATUS")
        cursor = terminal.screen.cursor
        rows = [row.rstrip() for row in terminal.screen.display]
    assert (cursor.y, cursor.x) == (next_row, 0)
    assert rows[next_row - len(shown) : next_row] == shown
    assert not any(rows[next_row:])


def test_output_which_follows_a_line_another_program_leaves_unfinished_is_written_below_it() -> None:
    with toolbar_on_an_emulated_terminal(Size(rows=8, columns=30)) as (app, terminal), app._command_toolbar_context():
        for name in ("one", "two"):
            with app.suspend_bottom_toolbar():
                terminal.write(name)
            app.poutput(f"after {name}")
    assert [row.rstrip() for row in terminal.screen.display[:6]] == ["before", "one", "after one", "two", "after two", ""]


@pytest.mark.parametrize("drawn", [True, False], ids=["toolbar drawn first", "opens at once"])
def test_line_which_another_program_leaves_unfinished_is_kept_by_a_pager(monkeypatch, drawn) -> None:
    """The pager can open before the terminal has said where the program left the cursor."""
    with toolbar_on_an_emulated_terminal(Size(rows=8, columns=30)) as (app, terminal):

        def quit_pager(ui) -> None:
            if ui.full_screen:
                send_keys(app, app.main_session.input, "q")

        app.main_session.app.after_render += quit_pager
        with app._command_toolbar_context():
            display = app._command_toolbar
            with app.suspend_bottom_toolbar():
                terminal.write("Password:")
            if drawn:
                draw_where_the_cursor_is_known(display)
            assert display.page("line\n" * 50, chop=False)
            draw_where_the_cursor_is_known(display)
        assert "\x1b[?1049h" in terminal.getvalue()
    assert [row.rstrip() for row in terminal.screen.display[:3]] == ["before", "Password:", ""]


@pytest.mark.parametrize(("column", "written"), [(3, ["\r\n"]), (0, [])])
def test_line_which_another_program_leaves_unfinished_on_a_windows_console_is_ended(column, written) -> None:
    """A Windows console is asked where its cursor is, and answers at once."""
    position = 0
    raw = []

    class Console(WindowsConsoleOutput):
        def get_win32_screen_buffer_info(self) -> SimpleNamespace:
            info = super().get_win32_screen_buffer_info()
            info.dwCursorPosition.X = position
            return info

        def write_raw(self, data: str) -> None:
            raw.append(data)

    stream = Terminal()
    with create_pipe_input() as pipe:
        output = Console(stream)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = stream
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar="STATUS")
            with app._command_toolbar_context(), app.suspend_bottom_toolbar():
                assert raw == []
                position = column
    assert raw == written


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        (["...\n"], ["Working...", "after"]),
        (["...", "++\n"], ["Working...++", "after"]),
        (["...", "++"], ["Working...++after", ""]),
        (["\rDone", "\n"], ["Doneing", "after"]),
        (["\n", "next"], ["Working", "nextafter"]),
    ],
)
def test_output_beside_a_pager_with_its_own_display_continues_an_unfinished_line(monkeypatch, written, shown) -> None:
    """The terminal puts the cursor back where the line stopped, and there is no toolbar below to keep it from."""
    size = Size(rows=24, columns=80)
    with create_pipe_input() as pipe:
        terminal = EmulatedTerminal(pipe, size)
        output = Vt100_Output(terminal, lambda: size)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = terminal
            app.main_session = PromptSession(input=pipe, output=output)
            app.poutput("before")
            app.poutput("Working", end="")
            with background_pager(app, pipe, monkeypatch) as paging:
                for text in written:
                    app.stdout.write(text)
                    app.stdout.flush()
                    app._command_toolbar._proxy.flush()
                    # Each text is written once the one before it has been, and the pager drawn again.
                    app._command_toolbar._call_in_ui(lambda: None)
                    assert wait_while_running(lambda seconds, text=text: until(lambda: text in terminal.getvalue(), seconds))
                send_keys(app, pipe, "q")
                paging.result(timeout=5)
            app.poutput("after")
    assert [row.rstrip() for row in terminal.screen.display[:3]] == ["before", *shown]


@pytest.mark.parametrize("error", [ValueError("toolbar"), EOFError()], ids=["ValueError", "EOFError"])
@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_display_whose_first_frame_fails_leaves_the_terminal_as_it_was(monkeypatch, capsys, display, error) -> None:
    """prompt-toolkit does not reset its renderer after a failure of its first frame, which can be after it was set up.

    A display started for the pager had its first frame enter the alternate screen and turn on bracketed paste. The
    output shown without the display would have been hidden behind that screen, once whatever was left unwritten was.
    An EOFError from get_bottom_toolbar() is such a failure too, which is reported. Only the terminal's input ending
    stops a display as an ordinary shutdown.
    """
    size = Size(rows=24, columns=80)

    def toolbar() -> str:
        raise error

    with create_pipe_input() as pipe:
        terminal = EmulatedTerminal(pipe, size)
        output = Vt100_Output(terminal, lambda: size)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = terminal
            app.use_builtin_pager = True
            app.pager = "cmd2-no-such-pager-program"
            app._unrunnable_pagers.add(app.pager)
            monkeypatch.setattr(app, "stdin", Terminal())
            monkeypatch.setenv("TERM", "xterm")
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar=toolbar)
            with app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext():
                app.ppaged(LONG_OUTPUT)
            # As the next write through prompt-toolkit does, such as one which sets the window's title.
            output.flush()
    written = terminal.getvalue()
    assert written.count("\x1b[?1049h") == written.count("\x1b[?1049l")
    assert written.count("\x1b[?2004h") == written.count("\x1b[?2004l")
    assert terminal.screen.display[-2].rstrip() == "row 099"
    assert repr(error) in capsys.readouterr().err


def test_command_toolbar_reports_an_error_from_just_after_its_first_frame(toolbar_app, monkeypatch, capsys) -> None:
    """The display can fail as soon as it has drawn its first frame, while the command thread hands the streams a proxy.

    Either the command thread finds the error then and reports it, or the display reports it as it stops, and only one
    of them does. Here the display stops while the proxy is made. Either way, that is before the command ends.
    """
    app, _, _ = toolbar_app
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    calls = 0

    def toolbar() -> str:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar
    exiting = threading.Event()
    exited = threading.Event()
    app_exited = command_toolbar.CommandToolbar._app_exited

    def note_exit(display: command_toolbar.CommandToolbar) -> None:
        exiting.set()
        app_exited(display)
        exited.set()

    class ProxyMadeAsTheDisplayStops(command_toolbar._ContextStdoutProxy):
        def __init__(self, *args, **kwargs) -> None:
            assert exiting.wait(5)
            # Let the display finish stopping first, unless it waits for the proxy to be handed over.
            exited.wait(0.1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "_app_exited", note_exit)
    monkeypatch.setattr(command_toolbar, "_ContextStdoutProxy", ProxyMadeAsTheDisplayStops)
    with app._command_toolbar_context():
        assert exited.wait(5)
        assert capsys.readouterr().err.count("broken toolbar") == 1
    assert "broken toolbar" not in capsys.readouterr().err


def test_command_toolbar_reports_an_error_it_stops_on_as_the_command_ends(toolbar_app, monkeypatch, capsys) -> None:
    """The display can fail just as the command ends, and stop after the command has begun to stop it.

    It then leaves the streams to the thread stopping it, which reports the error once the display has stopped.
    """
    app, _, _ = toolbar_app
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    broken = threading.Event()

    def toolbar() -> str:
        if broken.is_set():
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar
    app_exited = command_toolbar.CommandToolbar._app_exited

    def app_exited_once_pausing(display: command_toolbar.CommandToolbar) -> None:
        # As when the display's thread is slow to stop, and the command finishes meanwhile.
        deadline = time.monotonic() + 5
        while not display._pausing and time.monotonic() < deadline:
            time.sleep(0.005)
        app_exited(display)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "_app_exited", app_exited_once_pausing)
    with app._command_toolbar_context():
        display = app._command_toolbar
        broken.set()
        deadline = time.monotonic() + 5
        while display._error is None and time.monotonic() < deadline:
            time.sleep(0.005)
        assert display._error is not None
    assert capsys.readouterr().err.count("broken toolbar") == 1


def borrowed_settings(ui) -> tuple:
    """Return what a display changes of the main prompt's application while it runs, and puts back as it stops."""
    return (
        ui.layout,
        ui.key_bindings,
        ui.full_screen,
        ui.renderer.full_screen,
        ui.erase_when_done,
        list(ui.after_render._handlers),
        # The methods which a display replaces on the application's own output and input.
        vars(ui.output).get("erase_down"),
        vars(ui.output).get("write"),
        vars(ui.input).get("cooked_mode"),
    )


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_display_whose_thread_cannot_start_gives_the_application_back(request, monkeypatch, capsys, display) -> None:
    """A thread can fail to start, as when the process has as many as it may have. Stopping has no thread to wait for then.

    The display had already set up the main prompt's application for itself, and gives it back as it stops.
    """
    app, _, _ = request.getfixturevalue("toolbar_app" if display == "command toolbar" else "plain_app")
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    ui = app.main_session.app
    before = borrowed_settings(ui)
    start = threading.Thread.start

    def start_unless_display(thread: threading.Thread) -> None:
        if thread.name == "cmd2-toolbar":
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", start_unless_display)
    with mock.patch("subprocess.Popen") as external:
        external.return_value.returncode = 0
        with app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext():
            app.ppaged(LONG_OUTPUT)
    assert borrowed_settings(ui) == before
    assert app._command_toolbar is None
    assert "can't start new thread" in capsys.readouterr().err
    external.return_value.communicate.assert_called_once_with(LONG_OUTPUT.encode() + b"\n")


class FailingTerminal(Terminal):
    """A terminal which can no longer be written to once it has gone away."""

    gone = False

    def write(self, data: str) -> int:
        if self.gone:
            raise OSError(errno.EIO, "Input/output error")
        return super().write(data)


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_display_whose_terminal_fails_on_its_first_frame_reports_it_to_the_command(monkeypatch, display) -> None:
    """Resetting the terminal after a first frame which failed writes to it, which can fail again for the same reason."""
    escaped: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: escaped.append(args.exc_value))
    size = Size(rows=24, columns=80)
    stream = Terminal()
    with create_pipe_input() as pipe:
        terminal = FailingTerminal()
        output = Vt100_Output(terminal, lambda: size)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = stream
            app.use_builtin_pager = True
            app.pager = "cmd2-no-such-pager-program"
            app._unrunnable_pagers.add(app.pager)
            monkeypatch.setattr(app, "stdin", Terminal())
            monkeypatch.setenv("TERM", "xterm")
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar="STATUS")
            terminal.gone = True
            with app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext():
                app.ppaged(LONG_OUTPUT)
    assert escaped == []
    assert LONG_OUTPUT + "\n" in stream.getvalue()


def test_command_toolbar_which_stops_as_it_is_asked_to_gives_the_application_back(toolbar_app, monkeypatch) -> None:
    """A display can stop on its own, and close its loop, once a command which ends has found it running.

    A loop which is closed takes nothing, and says so by raising. The display has stopped, which is all that was to be
    asked of it, so the command carries on and gives the main prompt's application back.
    """
    app, _, _ = toolbar_app
    ui = app.main_session.app
    before = borrowed_settings(ui)
    with app._command_toolbar_context():
        display = app._command_toolbar
        thread = display._thread
        loop = ui.loop
        call_soon_threadsafe = loop.call_soon_threadsafe

        def call_once_the_display_has_stopped(callback, *args):
            if callback == display._exit:
                call_soon_threadsafe(ui.exit)
                thread.join()
            return call_soon_threadsafe(callback, *args)

        monkeypatch.setattr(loop, "call_soon_threadsafe", call_once_the_display_has_stopped)
    assert loop.is_closed()
    assert borrowed_settings(ui) == before
    assert app._command_toolbar is None


def test_builtin_pager_display_is_stopped_whenever_a_ctrl_c_arrives(plain_app, monkeypatch) -> None:
    """A Ctrl-C can arrive as soon as signal protection ends, which is before the next statement begins.

    Wherever protection ends while the pager has a display of its own, the display is stopped and its reservation given
    up before the KeyboardInterrupt goes on. A display left running would keep the terminal, and a reservation left held
    would keep the next prompt waiting for it.
    """
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    ui = app.main_session.app
    stdout = app.stdout
    before = borrowed_settings(ui)
    protection = app.sigint_protection = ProtectionWhichACtrlCFollows()
    assert page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
    times = protection.ended
    assert times >= 2
    for at in range(1, times + 1):
        protection.ended, protection.interrupted_at = 0, at
        with pytest.raises(KeyboardInterrupt):
            page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
        assert (at, ui.is_running, app._pager_display, app._command_toolbar) == (at, False, None, None)
        assert app.stdout is stdout
        assert borrowed_settings(ui) == before


@pytest.mark.parametrize("arrives", ["as the reservation is made", "as it is given up"])
def test_builtin_pager_gives_up_its_reservation_whenever_a_ctrl_c_arrives(plain_app, monkeypatch, arrives) -> None:
    """A reservation left held would keep the next prompt waiting for it.

    A Ctrl-C can arrive once the display is reserved, before the statement which follows. The reservation is given up
    then as well. It is given up under signal protection, where cmd2's handler raises nothing.
    """
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    stopped = False
    interrupted = False

    lock = app._pager_lock

    class Lock:
        def __enter__(self) -> bool:
            if arrives == "as it is given up" and stopped and not app.sigint_protection:
                raise KeyboardInterrupt
            return lock.acquire()

        def __exit__(self, *args: object) -> None:
            nonlocal interrupted
            lock.release()
            if arrives == "as the reservation is made" and app._pager_display is not None and not interrupted:
                interrupted = True
                raise KeyboardInterrupt

    app._pager_lock = Lock()
    stop = command_toolbar.CommandToolbar.stop

    def note_stop(display: command_toolbar.CommandToolbar) -> None:
        nonlocal stopped
        stop(display)
        stopped = True

    monkeypatch.setattr(command_toolbar.CommandToolbar, "stop", note_stop)
    try:
        frames = page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
    except KeyboardInterrupt:
        # pytest takes one which gets out of a test for a request to stop the whole run.
        frames = None
    assert app._pager_display is None
    assert app._pager_display_owner is None
    if arrives == "as the reservation is made":
        assert interrupted
        assert frames is None
    else:
        assert stopped
        assert frames


def test_builtin_pager_leaves_a_reservation_which_another_thread_made_meanwhile(plain_app, monkeypatch) -> None:
    """Another thread can reserve the terminal for its own pager while this one's output is rendered.

    This one then has no display, and gives up no reservation, which is the other thread's. That thread gives it up
    when the external pager asks for the terminal.
    """
    app, _, _ = plain_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    other = command_toolbar.CommandToolbar(app, stream=app.stdout)
    pager_columns = command_toolbar.CommandToolbar.pager_columns
    held_when_asked_for: list[command_toolbar.CommandToolbar | None] = []

    def reserve_for_another(display: command_toolbar.CommandToolbar) -> int:
        # ppaged() asks for the columns once it has found the terminal free, and before it renders.
        app._pager_display = other
        return pager_columns(display)

    def give_up_when_asked() -> None:
        other.pager_close_requested.wait()
        with app._pager_condition:
            held_when_asked_for.append(app._pager_display)
            app._pager_display = None
            app._pager_condition.notify_all()

    monkeypatch.setattr(command_toolbar.CommandToolbar, "pager_columns", reserve_for_another)
    owner = threading.Thread(target=give_up_when_asked)
    owner.start()
    try:
        with mock.patch("subprocess.Popen") as external:
            external.return_value.returncode = 0
            app.ppaged(LONG_OUTPUT)
    finally:
        other.pager_close_requested.set()
        owner.join()
    assert held_when_asked_for == [other]
    external.return_value.communicate.assert_called_once_with(LONG_OUTPUT.encode() + b"\n")


def test_output_held_until_a_display_stops_is_written_though_stopping_fails(plain_app, monkeypatch) -> None:
    """Text which fits after all once a display has started for it is written when the display has stopped.

    It has been taken as shown by then, so it is written even if stopping fails, as it does once every step is taken.
    """
    app, _, _ = plain_app
    app.use_builtin_pager = True
    stream = Terminal()
    app.stdout = stream
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    terminal = app.main_session.output
    terminal.size = Size(rows=24, columns=30)
    start = command_toolbar.CommandToolbar.start
    pause = command_toolbar.CommandToolbar._pause

    def widen(display: command_toolbar.CommandToolbar) -> None:
        start(display)
        terminal.size = Size(rows=24, columns=80)

    def pause_and_fail(display: command_toolbar.CommandToolbar) -> None:
        pause(display)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", widen)
    monkeypatch.setattr(command_toolbar.CommandToolbar, "_pause", pause_and_fail)
    text = "x" * 40
    with pytest.raises(OSError, match="Input/output error"):
        app.ppaged(text, chop=True)
    assert stream.getvalue() == text + "\n"
    assert app._pager_display is None


class TerminalWhichGoesAway(FailingTerminal):
    """A terminal which goes away as a given text is written to it."""

    def __init__(self, last_text: str) -> None:
        super().__init__()
        self.last_text = last_text

    def write(self, data: str) -> int:
        self.gone = self.gone or self.last_text in data
        return super().write(data)


@pytest.mark.parametrize(
    ("display", "last_text"), [("command toolbar", "\x1b[?2004h"), ("pager", "\x1b[?1049h")], ids=["command toolbar", "pager"]
)
def test_display_whose_terminal_goes_away_gives_the_application_back(monkeypatch, capsys, display, last_text) -> None:
    """A display which stops writes what is left of its streams' output, which fails if the terminal has gone away.

    That is the first step of stopping. The display still gives the main prompt's application back, which it had set up
    for itself before its first frame failed: by turning on bracketed paste, or by entering the alternate screen.
    """
    size = Size(rows=24, columns=80)
    with create_pipe_input() as pipe:
        terminal = TerminalWhichGoesAway(last_text)
        output = Vt100_Output(terminal, lambda: size, enable_cpr=False)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = terminal
            app.use_builtin_pager = True
            monkeypatch.setattr(app, "stdin", Terminal())
            monkeypatch.setenv("TERM", "xterm")
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar="STATUS")
            ui = app.main_session.app
            before = borrowed_settings(ui)
            with mock.patch("subprocess.Popen") as external:
                external.return_value.returncode = 0
                if display == "command toolbar":
                    with app._command_toolbar_context():
                        pass
                else:
                    app.ppaged(LONG_OUTPUT)
                    external.return_value.communicate.assert_called_once_with(LONG_OUTPUT.encode() + b"\n")
            assert terminal.gone
            assert borrowed_settings(ui) == before
            assert app._command_toolbar is None
    assert "Input/output error" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("toolbar", "drawn", "lines", "paged"),
    [
        ("STATUS", False, 22, False),
        ("STATUS", False, 23, True),
        ("STATUS\nMORE", True, 21, False),
        ("STATUS\nMORE", True, 22, True),
    ],
)
def test_short_output_beside_a_toolbar_leaves_it_the_rows_it_took_when_last_drawn(
    toolbar_app, monkeypatch, toolbar, drawn, lines, paged
) -> None:
    """Without a display to measure the toolbar on, ppaged() leaves it as many rows as it last took, and one before then."""
    app, pipe, output = toolbar_app
    app.use_builtin_pager = True
    app.main_session.bottom_toolbar = toolbar
    if drawn:
        with app._command_toolbar_context():
            pass
    text = "\n".join(["row"] * lines)
    assert bool(page_alone(app, pipe, monkeypatch, text, end="")) is paged
    assert (text in output.getvalue()) is not paged


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_output_which_may_continue_an_unfinished_line_leaves_it_a_row_to_wrap_onto(request, monkeypatch, display) -> None:
    """Earlier output can leave the cursor partway along its row, where the next text's first line begins, and may wrap.

    "12345678" leaves it in the ninth of ten columns. From the first column, "start", "bbb", "ccc" and the cursor's row
    would just fill a terminal 4 rows high, as they would one 5 rows high with "ddd" and a toolbar one row high. "start"
    wraps onto a second row, though, which would push the first off the screen. A text whose first line is empty
    continues nothing on that row.
    """
    app, pipe, _ = request.getfixturevalue("toolbar_app" if display == "command toolbar" else "plain_app")
    app.use_builtin_pager = True
    app.main_session.output.size = Size(rows=4 if display == "pager" else 5, columns=10)
    lines = ["bbb", "ccc"] if display == "pager" else ["bbb", "ccc", "ddd"]
    with (
        mock.patch("subprocess.Popen") as external,
        app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext(),
    ):
        assert page_alone(app, pipe, monkeypatch, "12345678", end="") == []
        assert page_alone(app, pipe, monkeypatch, "\n".join(["start", *lines]))
        assert page_alone(app, pipe, monkeypatch, "\n".join(["", *lines])) == []
    external.assert_not_called()


def test_command_toolbar_continues_an_unfinished_line_of_short_output(toolbar_app, monkeypatch) -> None:
    app, _, output = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    with app._command_toolbar_context():
        app.ppaged("first", end="")
        app.poutput("second")
    assert "firstsecond" in output.getvalue()


@pytest.mark.parametrize(
    ("encoding", "errors", "expected"),
    [
        ("cp1252", "strict", b"caf\xe9 \\u6f22\\U0001f642 end\n"),
        ("cp1252", "replace", b"caf\xe9 ?? end\n"),
        ("utf-8", "strict", "café 漢🙂 end\n".encode()),
    ],
)
def test_standalone_pager_escapes_only_unencodable_characters(plain_app, monkeypatch, encoding, errors, expected) -> None:
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    with io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors=errors, newline="") as stream:
        monkeypatch.setattr(stream, "isatty", lambda: True)
        monkeypatch.setattr(app, "stdout", stream)
        with mock.patch("subprocess.Popen") as external:
            assert page_alone(app, pipe, monkeypatch, "café 漢🙂 end") == []
        external.assert_not_called()
        assert stream.buffer.getvalue() == expected


@pytest.mark.parametrize("attribute", ["encoding", "errors"])
def test_builtin_pager_writes_output_which_fits_to_a_stream_which_names_no_known_codec(
    plain_app, monkeypatch, attribute
) -> None:
    """Such a stream is given the text as it is, and what it makes of that is up to it."""
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    codec = {"encoding": "ascii", "errors": "strict"} | {attribute: "cmd2-no-such-codec"}
    stream = type("OddTerminal", (Terminal,), codec)()
    app.stdout = stream
    assert page_alone(app, pipe, monkeypatch, "caf\N{LATIN SMALL LETTER E WITH ACUTE}") == []
    assert stream.getvalue() == "caf\N{LATIN SMALL LETTER E WITH ACUTE}\n"


@pytest.mark.parametrize(("chop", "count"), [(True, 30), (False, 360)])
def test_standalone_pager_measures_escaped_output_but_pages_original_text(plain_app, monkeypatch, chop, count) -> None:
    """The original fits on the terminal, but its CP1252-safe representation overflows it.

    The pager is drawn by prompt-toolkit's output, which is not the CP1252 stream here and can show the original.
    """
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    text = "漢" * count
    with io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="") as stream:
        monkeypatch.setattr(stream, "isatty", lambda: True)
        monkeypatch.setattr(app, "stdout", stream)
        with mock.patch.object(command_toolbar, "Pager", wraps=command_toolbar.Pager) as pager:
            assert page_alone(app, pipe, monkeypatch, text, chop=chop)
        pager.assert_called_once_with(text + "\n", chop=chop)
        assert not stream.buffer.getvalue()


@pytest.mark.parametrize(
    ("encoding", "text", "shown"),
    [
        ("cp1252", "café 漢🙂", b"caf\xe9 \\u6f22\\U0001f642"),
        ("utf-8", "café 漢🙂", "café 漢🙂".encode()),
        ("utf-8", "name \udcff", b"name \\udcff"),
    ],
    ids=["cp1252", "utf-8", "utf-8 surrogate"],
)
@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_builtin_pager_escapes_what_its_terminal_cannot_encode(monkeypatch, display, encoding, text, shown) -> None:
    """prompt-toolkit writes a character which its terminal's encoding lacks as a question mark, which says nothing of it.

    The pager shows such a character as the backslash escape which output written directly has for it.
    """
    size = Size(rows=24, columns=80)
    with create_pipe_input() as pipe, io.TextIOWrapper(io.BytesIO(), encoding=encoding, newline="") as terminal:
        monkeypatch.setattr(terminal, "isatty", lambda: True)
        output = Vt100_Output(terminal, lambda: size, enable_cpr=False)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = terminal
            app.use_builtin_pager = True
            toolbar = "STATUS" if display == "command toolbar" else None
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar=toolbar)
            app.main_session.app.ttimeoutlen = 0.01
            with (
                mock.patch("subprocess.Popen") as external,
                app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext(),
            ):
                assert page_alone(app, pipe, monkeypatch, "\n".join([text] * 100))
            external.assert_not_called()
            terminal.flush()
            written = terminal.buffer.getvalue()
    assert shown in written
    assert b"caf?" not in written
    assert b"name ?" not in written


@pytest.mark.parametrize(
    ("encoding", "legacy_console"),
    [(None, False), ("cmd2-no-such-codec", False), (AttributeError("encoding"), False), ("cp1252", True)],
    ids=["no encoding", "unknown codec", "stream without one", "legacy console"],
)
def test_builtin_pager_keeps_text_which_its_display_writes_as_it_is(plain_app, monkeypatch, encoding, legacy_console) -> None:
    """Only an output which encodes what it writes loses a character its encoding lacks.

    One whose stream names no encoding, or no codec, writes text to it as it is. A legacy Windows console is written to
    as UTF-16, whatever its stream's encoding is.
    """
    app, _, _ = plain_app
    output = app.main_session.output

    def named() -> str | None:
        if isinstance(encoding, Exception):
            raise encoding
        return encoding

    monkeypatch.setattr(output, "encoding", named)
    if legacy_console:
        monkeypatch.setattr(output, "get_win32_screen_buffer_info", mock.Mock(), raising=False)
    assert command_toolbar.CommandToolbar(app)._pager_text("café 漢") == "café 漢"


@pytest.mark.parametrize("errors", ["strict", "backslashreplace", "surrogateescape"])
def test_standalone_pager_measures_utf8_surrogates(plain_app, monkeypatch, errors) -> None:
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    app.main_session.output.size = Size(rows=24, columns=30)
    text = "\udcff" * 24
    with io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors=errors, newline="") as stream:
        monkeypatch.setattr(stream, "isatty", lambda: True)
        monkeypatch.setattr(app, "stdout", stream)
        with mock.patch.object(command_toolbar, "Pager", wraps=command_toolbar.Pager) as pager:
            frames = page_alone(app, pipe, monkeypatch, text, chop=True)
        if errors == "surrogateescape":
            assert not frames
            assert stream.buffer.getvalue() == b"\xff" * 24 + b"\n"
        else:
            assert frames
            # The display's encoding is UTF-8 as well, which has nothing for a surrogate, so the pager shows the escapes.
            pager.assert_called_once_with("\\udcff" * 24 + "\n", chop=True)
            assert not stream.buffer.getvalue()


def fail_pager_measurement(output, monkeypatch) -> None:
    """Fail the pager's size query without interfering with redraws on the UI thread."""
    get_size = output.get_size
    owner = threading.current_thread()

    def lose_size():
        if threading.current_thread() is owner:
            raise OSError("lost terminal size")
        return get_size()

    monkeypatch.setattr(output, "get_size", lose_size)


def test_builtin_pager_propagates_size_errors_on_a_shared_toolbar(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        with monkeypatch.context() as patch:
            fail_pager_measurement(toolbar.app.output, patch)
            with pytest.raises(OSError, match="lost terminal size"):
                toolbar.page("first", chop=False)

        assert toolbar.is_active
        assert toolbar.page("second", chop=False)
        assert not app._pager_display_disabled


def test_standalone_pager_loses_the_terminal_size_after_startup(plain_app, monkeypatch, capsys) -> None:
    app, pipe, output = plain_app
    app.use_builtin_pager = True
    start = command_toolbar.CommandToolbar.start
    get_size = app.main_session.output.get_size

    def start_display(display):
        start(display)
        fail_pager_measurement(display.app.output, monkeypatch)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", start_display)
    with mock.patch("subprocess.Popen") as external:
        page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
        assert app.stdout is output
        assert not app.main_session.app.is_running
        monkeypatch.setattr(app.main_session.output, "get_size", get_size)
        app.ppaged("second")
    assert external.return_value.communicate.call_args_list == [
        mock.call((LONG_OUTPUT + "\n").encode()),
        mock.call(b"second\n"),
    ]
    assert capsys.readouterr().err.count("lost terminal size") == 1


def test_standalone_pager_loses_the_terminal_size_after_rendering(plain_app, monkeypatch, capsys) -> None:
    """The width was available to Rich, but the pager can no longer tell whether the output fits."""
    app, _, _ = plain_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")

    class LoseSize:
        def __rich_console__(self, console, options):
            monkeypatch.setattr(app.main_session.output, "get_size", mock.Mock(side_effect=OSError("no size")))
            yield "first"

    with mock.patch("subprocess.Popen") as external:
        app.ppaged(LoseSize())
        app.ppaged("second")
    assert external.return_value.communicate.call_args_list == [mock.call(b"first\n"), mock.call(b"second\n")]
    assert capsys.readouterr().err.count("no size") == 1
    assert app._command_toolbar is None


@contextlib.contextmanager
def background_pager(app, pipe, monkeypatch, *, before_render=False):
    """Yield once the pager has installed its layout or drawn its first frame."""
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    ui = app.main_session.app
    opened = threading.Event()

    def observe(application):
        if shows_pager(application):
            opened.set()

    if before_render:
        # Hold the first frame until suspension has taken the terminal, also one which the toolbar's refresh asked for
        # just before the pager opened.
        redraw = ui._redraw

        def delay_frame(render_as_done: bool = False) -> None:
            if shows_pager(ui):
                opened.set()
            else:
                redraw(render_as_done)

        monkeypatch.setattr(ui, "_redraw", delay_frame)
    else:
        ui.after_render += observe
    try:
        with ThreadPoolExecutor() as executor:
            paging = executor.submit(app.ppaged, LONG_OUTPUT)
            display = None
            try:
                assert wait_for_pager(opened, paging.done)
                display = app._command_toolbar
                yield paging
            finally:
                if not paging.done():
                    send_keys(app, pipe, "q")
                    if display is not None and not wait_while_running(lambda seconds: paging_ends(paging, seconds)):
                        # The key reaches no pager, whose thread would be waited for without end.
                        display.pager_close_requested.set()
                elif display is not None and ui.is_running:
                    display.stop()
    finally:
        if not before_render:
            ui.after_render -= observe


@contextlib.contextmanager
def background_pager_which_starts(app, pipe, monkeypatch, executor) -> Iterator[Future]:
    """Call ppaged() on another thread, and close its pager in the end if the test has not."""
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    paging = executor.submit(app.ppaged, LONG_OUTPUT)
    try:
        yield paging
    finally:
        if not paging.done() and app._pager_display is not None:
            app._pager_display.pager_close_requested.set()


def paging_ends(paging: Future, seconds: float) -> bool:
    """Wait for ppaged() to return on another thread, and say whether it has."""
    with contextlib.suppress(FutureTimeoutError):
        paging.exception(timeout=seconds)
    return paging.done()


def run_on_another_thread(func, *args) -> None:
    """Call func on a thread of its own, and wait for it to return."""
    with ThreadPoolExecutor() as executor:
        executor.submit(func, *args).result(timeout=5)


@pytest.fixture
def paging_app(request, display) -> Iterator[tuple]:
    """An application with a toolbar which the test displays, or with none, so that the pager has a display of its own."""
    app, pipe, output = request.getfixturevalue("toolbar_app" if display == "command toolbar" else "plain_app")
    with app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext():
        yield app, pipe, output


def test_command_which_ends_on_another_thread_leaves_the_terminal_to_a_stuck_display(plain_app) -> None:
    """A display which would not stop still reads keys, for which it keeps the terminal in raw mode."""
    app, _, _ = plain_app
    with mock.patch.object(app, "_restore_terminal_settings") as restored:
        app._display_holding_terminal = object()
        run_on_another_thread(app.onecmd_plus_hooks, "help")
        restored.assert_not_called()
        app._display_holding_terminal = None
        run_on_another_thread(app.onecmd_plus_hooks, "help")
        restored.assert_called_once_with()


def test_suspension_does_not_wait_for_good_for_a_pager_which_cannot_close(toolbar_app, monkeypatch) -> None:
    """A pager closes on the display's thread, which a toolbar callback that does not return holds."""
    app, _, _ = toolbar_app
    wait = app._pager_condition.wait_for
    with app._command_toolbar_context():
        display = app._command_toolbar
        another_thread = -1
        display._paging.append(another_thread)
        # Only the wait for the pager is cut short. The display does stop, in its own time.
        monkeypatch.setattr(app._pager_condition, "wait_for", lambda closed, timeout=None: wait(closed, timeout and 0.01))
        with app.suspend_bottom_toolbar():
            assert not display.app.is_running
        display._paging.remove(another_thread)


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_command_which_ends_on_another_thread_leaves_the_pager_open(paging_app, monkeypatch) -> None:
    """What a command does as it ends is no reason to take the terminal from someone who reads another one's output."""
    app, pipe, _ = paging_app
    ran = []
    monkeypatch.setattr(app, "do_quiet", lambda _: ran.append("command"), raising=False)
    app._cmdfinalization_hooks.append(lambda data: ran.append("hook") or data)
    restore = mock.patch.object(app, "_restore_terminal_settings")
    with background_pager(app, pipe, monkeypatch) as paging:
        with restore as restored:
            run_on_another_thread(app.onecmd_plus_hooks, "quiet")
        assert ran == ["command", "hook"]
        assert shows_pager(app.main_session.app)
        assert not paging.done()
        # A display has the terminal in raw mode, to read the pager's keys.
        restored.assert_not_called()
        send_keys(app, pipe, "q")
        paging.result(timeout=5)


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
@pytest.mark.parametrize("by", ["PyBridge", "redirection"])
def test_capture_on_another_thread_leaves_the_pager_open(paging_app, monkeypatch, tmp_path, by) -> None:
    """Someone reads the pager. That another command's output goes elsewhere is no reason to take it from them."""
    app, pipe, output = paging_app
    captured = tmp_path / "help.txt"
    with background_pager(app, pipe, monkeypatch) as paging:
        if by == "PyBridge":
            run_on_another_thread(lambda: captured.write_text(PyBridge(app)("help").stdout, encoding="utf-8"))
        else:
            run_on_another_thread(app.onecmd_plus_hooks, f'help > "{captured}"')
        assert "Cmd2 Commands" in captured.read_text(encoding="utf-8")
        assert shows_pager(app.main_session.app)
        assert not app._toolbar_suspensions
        send_keys(app, pipe, "q")
        paging.result(timeout=5)
    assert "Cmd2 Commands" not in output.getvalue()


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
@pytest.mark.parametrize("by", ["PyBridge", "redirection"])
def test_capture_which_outlasts_the_pager_puts_back_the_terminal_itself(
    paging_app, monkeypatch, tmp_path, request, display, by
) -> None:
    """The capture began with streams which a display had wrapped. That has stopped by the time they are put back."""
    app, pipe, output = paging_app
    stderr = Terminal()
    held, go_on = threading.Event(), threading.Event()

    def do_hold(_: object) -> None:
        held.set()
        assert go_on.wait(5)
        app.poutput("captured")

    monkeypatch.setattr(app, "do_hold", do_hold, raising=False)
    captured = tmp_path / "held.txt"

    def capture() -> None:
        if by == "PyBridge":
            captured.write_text(PyBridge(app)("hold").stdout, encoding="utf-8")
        else:
            app.onecmd_plus_hooks(f'hold > "{captured}"')

    if display == "command toolbar":
        # The fixture's toolbar would have to stop before this test ends
        app._stop_command_toolbar(app._command_toolbar)
        monkeypatch.setattr(app, "_stop_command_toolbar", mock.Mock())
    monkeypatch.setattr(sys, "stderr", stderr)
    with ThreadPoolExecutor() as executor:
        try:
            if display == "command toolbar":
                toolbar = app._start_command_toolbar()
                capturing = executor.submit(capture)
                assert held.wait(5)
                type(app)._stop_command_toolbar(app, toolbar)
            else:
                with background_pager(app, pipe, monkeypatch) as paging:
                    capturing = executor.submit(capture)
                    assert held.wait(5)
                    send_keys(app, pipe, "q")
                    paging.result(timeout=5)
        finally:
            go_on.set()
        capturing.result(timeout=5)
    assert captured.read_text(encoding="utf-8") == "captured\n"
    assert app.stdout is output
    assert sys.stderr is stderr


def test_capture_waits_for_the_pager_to_start(plain_app, monkeypatch) -> None:
    """A display which starts replaces the streams a capture does. What it wrapped of the capture's would be shown instead."""
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    starting, release = threading.Event(), threading.Event()
    start = command_toolbar.CommandToolbar.start

    def hold_start(display: command_toolbar.CommandToolbar) -> None:
        starting.set()
        assert release.wait(5)
        start(display)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", hold_start)
    with ThreadPoolExecutor() as executor, background_pager_which_starts(app, pipe, monkeypatch, executor) as paging:
        assert starting.wait(5)
        capturing = executor.submit(PyBridge(app), "help")
        try:
            assert until(lambda: app._toolbar_suspensions, 5)
            assert not capturing.done()
            assert not isinstance(app.stdout, StdSim)
        finally:
            release.set()
        assert "Cmd2 Commands" in capturing.result(timeout=5).stdout
        # The capture can end before the pager has opened. A key typed by then would be kept for the next prompt.
        assert wait_while_running(lambda seconds: until(lambda: shows_pager(app.main_session.app), seconds))
        send_keys(app, pipe, "q")
        paging.result(timeout=5)


def test_command_which_ends_on_another_thread_puts_the_terminal_right(plain_app) -> None:
    """With no display to do it as it stops, the settings are restored as they are on the main thread."""
    app, _, _ = plain_app
    with mock.patch.object(app, "_restore_terminal_settings") as restored:
        run_on_another_thread(app.onecmd_plus_hooks, "set quiet true")
    restored.assert_called_once_with()


def test_command_toolbar_starts_while_a_command_ends_on_another_thread(toolbar_app) -> None:
    """A finalization hook which takes its time there does not leave the next command without its toolbar."""
    app, _, _ = toolbar_app
    in_hook, started = threading.Event(), threading.Event()

    def hook(data):
        in_hook.set()
        assert started.wait(5)
        return data

    app._cmdfinalization_hooks.append(hook)
    with ThreadPoolExecutor() as executor:
        command = executor.submit(app.onecmd_plus_hooks, "set quiet true")
        try:
            assert in_hook.wait(5)
            with app._command_toolbar_context():
                assert app._command_toolbar is not None
                assert app._command_toolbar.is_active
        finally:
            started.set()
        command.result(timeout=5)


@pytest.mark.parametrize("display", ["command toolbar"])
@pytest.mark.parametrize("before_render", [True, False])
@pytest.mark.parametrize("lasts", [True, False])
def test_suspension_closes_a_pager_which_another_thread_opened_in_the_toolbar(
    paging_app, monkeypatch, before_render, lasts
) -> None:
    """The pager's thread would otherwise wait for good, as the toolbar comes back with its own layout and keys.

    That takes a suspension which is over before the thread next looks whether the toolbar runs.
    """
    app, pipe, output = paging_app
    toolbar = app._command_toolbar
    own = (toolbar._layout, toolbar._bindings)
    with (
        mock.patch("subprocess.Popen") as external,
        background_pager(app, pipe, monkeypatch, before_render=before_render) as paging,
    ):
        with app.suspend_bottom_toolbar():
            assert not toolbar.is_active
            # What no one has seen is written before the terminal is lent out. No external pager competes for its keys.
            assert output.getvalue().count(LONG_OUTPUT) == int(before_render)
            if lasts:
                paging.result(timeout=5)
        paging.result(timeout=1)
        external.assert_not_called()
        assert toolbar.is_active
        ui = app.main_session.app
        assert (ui.layout, ui.key_bindings, ui.full_screen, ui.renderer.full_screen) == (*own, False, False)
        assert not toolbar._paging
        assert not toolbar._pausers


@pytest.mark.parametrize("display", ["command toolbar"])
def test_pager_does_not_open_in_a_toolbar_which_is_about_to_be_suspended(paging_app, monkeypatch) -> None:
    """The text is written instead, since whoever suspends the toolbar has the terminal next."""
    app, _, output = paging_app
    toolbar = app._command_toolbar
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    app.use_builtin_pager = True
    with (
        mock.patch("subprocess.Popen") as external,
        mock.patch.object(toolbar, "_show_pager") as shown,
        toolbar._pagers_closed(),
    ):
        run_on_another_thread(app.ppaged, LONG_OUTPUT)
    shown.assert_not_called()
    external.assert_not_called()
    # Suspending the toolbar writes what is on its way to the terminal.
    with app.suspend_bottom_toolbar():
        assert output.getvalue().count(LONG_OUTPUT) == 1


def display_settings(ui) -> tuple:
    """What a pager changes of the application it is shown in."""
    return (ui.layout, ui.key_bindings, ui.full_screen, ui.renderer.full_screen, ui.editing_mode)


@contextlib.contextmanager
def two_pagers(app, pipe, monkeypatch, closes_first) -> Iterator[tuple[Future, Future]]:
    """Open pagers on two threads. Once both are to close, one waits for the other, "below" or "on top", to do so."""
    ui = app.main_session.app
    with background_pager(app, pipe, monkeypatch) as first, ThreadPoolExecutor() as executor:
        display, layout = app._command_toolbar, ui.layout
        [below] = display._paging
        second = executor.submit(app.ppaged, LONG_OUTPUT)
        assert wait_while_running(lambda seconds: until(lambda: ui.layout is not layout and shows_pager(ui), seconds))
        check_running = display._check_running

        def check_in_order() -> None:
            closes = display._pausers or display.pager_close_requested.is_set() or not display._thread.is_alive()
            if closes and (threading.get_ident() == below) != (closes_first == "below"):
                until(lambda: len(display._paging) < 2, 5)
            check_running()

        monkeypatch.setattr(display, "_check_running", check_in_order)
        yield first, second


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
@pytest.mark.parametrize("closes_first", ["below", "on top"])
def test_suspension_closes_the_pagers_of_several_threads(paging_app, monkeypatch, display, closes_first) -> None:
    """The application has its own settings back after the last of them, whichever that is."""
    app, pipe, output = paging_app
    ui = app.main_session.app
    before = display_settings(ui)
    with two_pagers(app, pipe, monkeypatch, closes_first) as pagers:
        with app.suspend_bottom_toolbar():
            for pager in pagers:
                pager.result(timeout=5)
            assert not ui.is_running
            assert display == "command toolbar" or display_settings(ui) == before
        assert ui.is_running == (display == "command toolbar")
        assert display_settings(ui) == before
    # Both were on the screen, so neither is written as well
    assert LONG_OUTPUT not in output.getvalue()


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
@pytest.mark.parametrize("closes_first", ["below", "on top"])
def test_display_which_fails_under_two_pagers_gives_back_its_settings(paging_app, monkeypatch, closes_first) -> None:
    """The main prompt would be left with a pager's otherwise, such as its emacs keys for someone who uses vi's."""
    app, pipe, _ = paging_app
    ui = app.main_session.app
    monkeypatch.setattr(ui, "editing_mode", EditingMode.VI)
    with mock.patch("subprocess.Popen"), two_pagers(app, pipe, monkeypatch, closes_first) as pagers:
        fail_display(app)
        for pager in pagers:
            pager.result(timeout=5)
        # The external pager which takes over has the terminal lent to it, so the application is the main prompt's again.
        assert ui.layout is app.main_session.layout
        assert (ui.full_screen, ui.renderer.full_screen, ui.editing_mode) == (False, False, EditingMode.VI)


def fail_display(app) -> None:
    """Have the running display stop after an error, as one which the toolbar's callback raises."""
    loop = app.main_session.app.loop
    loop.call_soon_threadsafe(app._command_toolbar._loop_error, loop, {"exception": RuntimeError("callback failed")})


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_pagers_which_open_at_the_same_moment_close_one_by_one(paging_app, monkeypatch) -> None:
    """The one below has the screen and the keys back then, though it was not open yet as the other thread began."""
    app, pipe, _ = paging_app
    ui = app.main_session.app
    app.use_builtin_pager = True
    show, call_in_ui = command_toolbar.CommandToolbar._show_pager, command_toolbar.CommandToolbar._call_in_ui
    opening, both = threading.local(), threading.Barrier(2)

    def note_and_show(self, pager) -> bool:
        opening.now = True
        return show(self, pager)

    def open_together(self, func) -> object:
        if getattr(opening, "now", False):
            opening.now = False
            both.wait(5)
            if threading.get_ident() != self._paging[0]:
                assert until(lambda: self._open_pagers, 5)
        return call_in_ui(self, func)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "_show_pager", note_and_show)
    monkeypatch.setattr(command_toolbar.CommandToolbar, "_call_in_ui", open_together)
    with ThreadPoolExecutor() as executor, background_pager_which_starts(app, pipe, monkeypatch, executor) as first:
        assert until(lambda: both.n_waiting, 5)
        pagers = [first, executor.submit(app.ppaged, LONG_OUTPUT)]
        display = app._command_toolbar
        try:
            assert until(lambda: len(display._open_pagers) == 2, 5)
            for left in (1, 0):
                assert shows_pager(ui)
                send_keys(app, pipe, "q")
                assert until(lambda left=left: sum(not pager.done() for pager in pagers) == left, 5)
        finally:
            display.pager_close_requested.set()


def test_command_whose_shared_display_failed_starts_none_of_its_own(plain_app, monkeypatch) -> None:
    """The rest of the command uses the external pager, as it does on the thread which the display was started for."""
    app, pipe, _ = plain_app
    ui = app.main_session.app

    def page_twice(_) -> None:
        app.ppaged(LONG_OUTPUT)
        app.ppaged(LONG_OUTPUT)

    monkeypatch.setattr(app, "do_pages", page_twice, raising=False)
    with (
        mock.patch("subprocess.Popen") as external,
        background_pager(app, pipe, monkeypatch) as first,
        ThreadPoolExecutor() as executor,
    ):
        below = ui.layout
        command = executor.submit(app.onecmd_plus_hooks, "pages")
        assert wait_while_running(lambda seconds: until(lambda: ui.layout is not below and shows_pager(ui), seconds))
        with mock.patch.object(app, "_page_on_own_display", return_value=False) as starts:
            fail_display(app)
            first.result(timeout=5)
            command.result(timeout=5)
        starts.assert_not_called()
        assert external.call_count >= 2


def test_output_paged_as_the_pager_of_another_thread_closes_is_written(plain_app, monkeypatch) -> None:
    """The display ends with the pager it was started for, before anyone can have read the one which has just opened."""
    app, pipe, output = plain_app
    ui = app.main_session.app
    with (
        mock.patch("subprocess.Popen") as external,
        background_pager(app, pipe, monkeypatch) as first,
        ThreadPoolExecutor() as executor,
    ):
        display, below = app._command_toolbar, ui.layout
        show, stop, drawn = display._show_pager, display.stop, threading.Event()

        def show_late(pager) -> bool:
            send_keys(app, pipe, "q")
            assert until(lambda: display._paging == [threading.get_ident()], 5)
            return show(pager)

        def stop_late() -> None:
            assert drawn.wait(5)
            stop()

        def observe(_) -> None:
            if ui.layout is not below and shows_pager(ui):
                drawn.set()

        monkeypatch.setattr(display, "_show_pager", show_late)
        monkeypatch.setattr(display, "stop", stop_late)
        ui.after_render += observe
        try:
            second = executor.submit(app.ppaged, "\n".join(f"line {number}" for number in range(100)))
            second.result(timeout=5)
            first.result(timeout=5)
        finally:
            ui.after_render -= observe
        external.assert_not_called()
    assert output.getvalue().count("line 50\n") == 1


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_output_which_fits_stays_out_of_what_another_thread_captures(paging_app, monkeypatch) -> None:
    """A third thread can replace self.stdout while a second one pages its output beside the pager of the first."""
    app, pipe, output = paging_app
    fits, captured = command_toolbar.CommandToolbar.write_if_fits, io.StringIO()

    def write_while_captured(self, *args, **kwargs) -> bool:
        with mock.patch.object(app, "stdout", captured):
            return fits(self, *args, **kwargs)

    with background_pager(app, pipe, monkeypatch) as paging:
        monkeypatch.setattr(command_toolbar.CommandToolbar, "write_if_fits", write_while_captured)
        run_on_another_thread(app.ppaged, "done")
        send_keys(app, pipe, "q")
        paging.result(timeout=5)
    assert not captured.getvalue()
    # Suspending the toolbar writes what is on its way to the terminal.
    with app.suspend_bottom_toolbar():
        assert output.getvalue().count("done\n") == 1


def test_output_for_the_stream_a_display_has_wrapped_since_goes_through_the_wrapper(plain_app, monkeypatch) -> None:
    """ppaged() can have begun just before another thread's display started, which draws on that stream."""
    app, pipe, output = plain_app
    with background_pager(app, pipe, monkeypatch) as paging:
        assert app.stdout.original is output
        with mock.patch.object(app.stdout, "write", wraps=app.stdout.write) as write:
            run_on_another_thread(lambda: app._command_toolbar.page("done\n", chop=False, stream=output))
        write.assert_called_once_with("done\n")
        send_keys(app, pipe, "q")
        paging.result(timeout=5)


def test_output_paged_by_a_signal_handler_beside_its_threads_own_pager_is_kept(plain_app, monkeypatch) -> None:
    """Python runs the handler while the main thread waits for the pager. All of it is written once that has closed."""
    app, pipe, output = plain_app
    with background_pager(app, pipe, monkeypatch) as paging:
        display = app._command_toolbar
        check_running, handled = display._check_running, threading.Event()

        def run_handler() -> None:
            check_running()
            if not handled.is_set():
                handled.set()
                app.ppaged("status one")
                app.ppaged("status two")

        monkeypatch.setattr(display, "_check_running", run_handler)
        assert handled.wait(5)
        assert "status" not in output.getvalue()
        send_keys(app, pipe, "q")
        paging.result(timeout=5)
    assert "status one\nstatus two\n" in output.getvalue()


def test_input_which_arrives_as_the_display_closes_is_no_failure(plain_app, monkeypatch, capsys) -> None:
    """On a legacy Windows console, that is the q which closed the pager being let go of.

    prompt-toolkit waits for input there on a thread of the loop's executor, and starts another wait for what comes next.
    """
    app, pipe, _ = plain_app
    with background_pager(app, pipe, monkeypatch) as paging:
        display, loop = app._command_toolbar, app.main_session.app.loop
        closing, refused = threading.Event(), []
        shut_down = loop.shutdown_default_executor

        async def shut_down_and_note(*args) -> None:
            closing.set()
            await shut_down(*args)

        def wait_again() -> None:
            try:
                loop.run_in_executor(None, closing.wait, 5)
            except RuntimeError as exc:
                refused.append(exc)
                raise

        def wait_for_input() -> None:
            assert closing.wait(5)
            # The loop refuses more work once it has begun to wait for this thread
            until(lambda: getattr(loop, "_executor_shutdown_called", True), 5)
            loop.call_soon_threadsafe(wait_again)

        monkeypatch.setattr(loop, "shutdown_default_executor", shut_down_and_note)
        loop.call_soon_threadsafe(loop.run_in_executor, None, wait_for_input)
        send_keys(app, pipe, "q")
        paging.result(timeout=5)
        assert refused
        assert not display.failed
    assert not capsys.readouterr().err


def test_ctrl_c_which_was_held_back_is_dropped_if_another_one_raises_first(plain_app) -> None:
    """Whoever goes on after the KeyboardInterrupt has been told. A later write is not to raise it again."""
    app, _, _ = plain_app
    hold, handled = command_toolbar.SigintHold(app), []
    second = mock.patch.object(hold._other_handler, "put_back", side_effect=KeyboardInterrupt)
    with second, pytest.raises(KeyboardInterrupt), hold:
        assert hold.hold(lambda: handled.append("first"))
    with hold:
        pass
    assert not handled


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_output_paged_on_another_thread_which_fits_leaves_the_pager_open(paging_app, monkeypatch) -> None:
    """It is written as poutput() would write it, and no external pager takes the terminal for it."""
    app, pipe, output = paging_app
    with mock.patch("subprocess.Popen") as external, background_pager(app, pipe, monkeypatch) as paging:
        with mock.patch.object(app.stdout, "write", wraps=app.stdout.write) as write:
            run_on_another_thread(app.ppaged, "done")
        # Not to the terminal itself, which the display draws on
        write.assert_any_call("done\n")
        assert shows_pager(app.main_session.app)
        assert not paging.done()
        send_keys(app, pipe, "q")
        paging.result(timeout=5)
        external.assert_not_called()
    assert output.getvalue().count("done\n") == 1


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_output_paged_on_another_thread_opens_over_the_pager(paging_app, monkeypatch) -> None:
    """The keys go to the pager on top until that is closed, and to the one below it after."""
    app, pipe, _ = paging_app
    ui = app.main_session.app
    with (
        mock.patch("subprocess.Popen") as external,
        background_pager(app, pipe, monkeypatch) as first,
        ThreadPoolExecutor() as executor,
    ):
        below = ui.layout
        second = executor.submit(app.ppaged, LONG_OUTPUT)
        assert wait_while_running(lambda seconds: until(lambda: ui.layout is not below and shows_pager(ui), seconds))
        with mock.patch.object(ui.output, "quit_alternate_screen") as leaves_the_screen:
            send_keys(app, pipe, "q")
            second.result(timeout=5)
        leaves_the_screen.assert_not_called()
        assert ui.layout is below
        assert not first.done()
        send_keys(app, pipe, "q")
        first.result(timeout=5)
        external.assert_not_called()


def test_output_paged_as_a_display_of_another_thread_is_to_close_is_written(plain_app, monkeypatch) -> None:
    """Whoever has asked for the terminal gets it next, so no pager opens. The text is written before that."""
    app, pipe, output = plain_app
    with (
        mock.patch("subprocess.Popen") as external,
        background_pager(app, pipe, monkeypatch) as paging,
        ThreadPoolExecutor() as executor,
    ):
        display = app._command_toolbar
        show = display._show_pager

        def request_and_show(pager) -> bool:
            display.pager_close_requested.set()
            return show(pager)

        monkeypatch.setattr(display, "_show_pager", request_and_show)
        second = executor.submit(app.ppaged, "\n".join(f"line {number}" for number in range(100)))
        second.result(timeout=5)
        paging.result(timeout=5)
        external.assert_not_called()
    assert output.getvalue().count("line 50\n") == 1


def test_suspension_which_outlasts_a_command_leaves_its_toolbar_stopped(toolbar_app) -> None:
    """The main prompt has its application back once the command has ended, and another thread is not to take it again."""
    app, _, output = toolbar_app
    ui = app.main_session.app
    before = borrowed_settings(ui)
    suspended, ended = threading.Event(), threading.Event()

    def suspend() -> None:
        with app.suspend_bottom_toolbar():
            suspended.set()
            assert ended.wait(5)

    with ThreadPoolExecutor() as executor:
        with app._command_toolbar_context():
            suspension = executor.submit(suspend)
            assert suspended.wait(5)
        ended.set()
        suspension.result(timeout=5)
    try:
        assert not ui.is_running
        assert borrowed_settings(ui) == before
        assert app.stdout is output
    finally:
        if ui.is_running:
            ui.loop.call_soon_threadsafe(ui.exit)


def test_command_which_ends_closes_a_pager_which_another_thread_opened_in_its_toolbar(toolbar_app, monkeypatch) -> None:
    """The pager gives back the settings it found before the main prompt has its application again, not after."""
    app, pipe, output = toolbar_app
    before = borrowed_settings(app.main_session.app)
    with contextlib.ExitStack() as command:
        command.enter_context(app._command_toolbar_context())
        with background_pager(app, pipe, monkeypatch) as paging:
            command.close()
            assert borrowed_settings(app.main_session.app)[:5] == before[:5]
            paging.result(timeout=5)
            assert borrowed_settings(app.main_session.app)[:5] == before[:5]
    assert app.stdout is output


def test_toolbar_is_not_stopped_while_another_thread_pauses_it(toolbar_app) -> None:
    app, _, _ = toolbar_app
    pausing, stopping = threading.Event(), threading.Event()
    overlapped = []

    def suspend() -> None:
        with app.suspend_bottom_toolbar():
            pass

    with ThreadPoolExecutor() as executor, app._command_toolbar_context():
        toolbar = app._command_toolbar
        pause = toolbar._pause

        def slow_pause() -> None:
            if pausing.is_set():
                stopping.set()
            else:
                pausing.set()
                overlapped.append(stopping.wait(0.05))
            pause()

        toolbar._pause = slow_pause
        suspension = executor.submit(suspend)
        assert pausing.wait(5)
    suspension.result(timeout=5)
    assert overlapped == [False]
    assert not app.main_session.app.is_running


def test_thread_does_not_wait_for_a_pager_of_its_own(toolbar_app) -> None:
    """A signal handler can suspend the toolbar while the thread it interrupts pages."""
    app, _, _ = toolbar_app

    def suspend_while_paging() -> None:
        with toolbar._paging_here(), toolbar._pagers_closed():
            pass

    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        assert returns_within(5, suspend_while_paging)


def test_pager_does_not_open_in_a_toolbar_which_has_been_suspended_since(toolbar_app) -> None:
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        with app.suspend_bottom_toolbar():
            with pytest.raises(command_toolbar._NotRunningError), toolbar._paging_here():
                pytest.fail("The pager would change what the main prompt's application shows")
            assert not toolbar._paging


def test_toolbar_comes_back_when_the_last_suspension_ends(toolbar_app) -> None:
    """Each thread which suspends it has the terminal until it is done, whichever suspended it first."""
    app, _, _ = toolbar_app
    suspended, over = threading.Event(), threading.Event()

    def suspend() -> None:
        with app.suspend_bottom_toolbar():
            suspended.set()
            assert over.wait(5)

    with app._command_toolbar_context(), ThreadPoolExecutor() as executor:
        toolbar = app._command_toolbar
        with app.suspend_bottom_toolbar():
            second = executor.submit(suspend)
            assert suspended.wait(5)
        try:
            assert not toolbar.is_active
        finally:
            over.set()
        second.result(timeout=5)
        assert toolbar.is_active


def test_output_goes_above_a_toolbar_which_another_thread_suspended(toolbar_app, monkeypatch) -> None:
    """The toolbar comes back on the thread whose suspension ends, which has another current application session.

    Its output is not where the toolbar draws. What the command writes from then on is not to go there.
    """
    app, _, output = toolbar_app
    writers = []
    write = output.write

    def note_writer(text: str) -> int:
        if "LATER" in text:
            writers.append(threading.current_thread().name)
        return write(text)

    monkeypatch.setattr(output, "write", note_writer)

    def suspend() -> None:
        with app.suspend_bottom_toolbar():
            pass

    with app._command_toolbar_context():
        run_on_another_thread(suspend)
        app.poutput("LATER")
    assert writers == ["cmd2-toolbar"]


def test_suspension_whose_pause_fails_does_not_bring_the_toolbar_back(toolbar_app) -> None:
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        with (
            mock.patch.object(toolbar, "_pause", side_effect=OSError("gone")),
            mock.patch.object(toolbar, "_resume") as resume,
            pytest.raises(OSError, match="gone"),
            app.suspend_bottom_toolbar(),
        ):
            pytest.fail("The terminal was not handed over")
        resume.assert_not_called()
        assert not toolbar._suspensions
        assert not app._toolbar_suspensions


@pytest.mark.parametrize("before_render", [True, False])
def test_standalone_pager_stays_closed_after_suspension(plain_app, monkeypatch, before_render) -> None:
    """The temporary display must give the next prompt its application and input back."""
    app, pipe, output = plain_app
    with (
        mock.patch("subprocess.Popen") as external,
        background_pager(app, pipe, monkeypatch, before_render=before_render) as paging,
    ):
        with app.suspend_bottom_toolbar():
            assert app._command_toolbar is None
            assert not app.main_session.app.is_running
            assert output.getvalue().count(LONG_OUTPUT + "\n") == int(before_render)
            paging.result(timeout=5)
        external.assert_not_called()
        assert not app.main_session.app.is_running
        assert app.stdout is output
    assert app._read_raw_input("Next: ", app.main_session, pre_run=lambda: pipe.send_text("answer\n")) == "answer"


@pytest.mark.parametrize("before_render", [True, False])
def test_pybridge_on_the_main_thread_closes_a_standalone_pager(plain_app, monkeypatch, before_render) -> None:
    """A prompt is what comes next there, so the command takes the terminal back as it ends. The capture is only its own."""
    app, pipe, output = plain_app
    stderr = Terminal()
    monkeypatch.setattr(sys, "stderr", stderr)
    with background_pager(app, pipe, monkeypatch, before_render=before_render) as paging:
        result = PyBridge(app)("help")
        paging.result(timeout=5)

    assert "Cmd2 Commands" in result.stdout
    assert "row 000" not in result.stdout
    assert not result.stderr
    assert output.getvalue().count(LONG_OUTPUT + "\n") == int(before_render)
    assert app.stdout is output
    assert sys.stderr is stderr
    assert not app.main_session.app.is_running


@pytest.mark.parametrize("redirector", [">", ">>"])
@pytest.mark.parametrize("clipboard", [False, True], ids=["file", "clipboard"])
@pytest.mark.parametrize("before_render", [True, False])
def test_redirected_command_can_close_a_standalone_pager(
    plain_app, monkeypatch, tmp_path, redirector, clipboard, before_render
) -> None:
    """The pager stays open until the command asks for the terminal. What is put back as the command ends is that itself."""
    app, pipe, output = plain_app
    destination = tmp_path / "redirected.txt"
    destination.write_text("previous\n", encoding="utf-8")
    target = "" if clipboard else f' "{destination}"'
    running = []

    def command(statement, **kwargs):
        running.append(app.main_session.app.is_running)
        with app.suspend_bottom_toolbar():
            app.poutput("command output")
        return False

    with (
        mock.patch("cmd2.cmd2.get_paste_buffer", return_value="previous\n"),
        mock.patch("cmd2.cmd2.write_to_paste_buffer") as copy,
        mock.patch.object(app, "onecmd", side_effect=command),
        background_pager(app, pipe, monkeypatch, before_render=before_render) as paging,
    ):
        app.onecmd_plus_hooks(f"custom {redirector}{target}")
        paging.result(timeout=5)
    expected = ("previous\n" if redirector == ">>" else "") + "command output\n"
    if clipboard:
        copy.assert_called_once_with(expected)
    else:
        assert destination.read_text(encoding="utf-8") == expected
    assert app.stdout is output
    assert running == [True]
    assert output.getvalue().count(LONG_OUTPUT + "\n") == int(before_render)


@pytest.mark.usefixtures("short_pipe_start_wait")
def test_pipeline_restores_stdout_after_closing_standalone_pager(plain_app, monkeypatch, tmp_path) -> None:
    app, pipe, _ = plain_app
    destination = tmp_path / "terminal.txt"
    with destination.open("w+") as handle:
        terminal = FileTerminal(handle)
        app.stdout = terminal
        with background_pager(app, pipe, monkeypatch) as paging:
            app.onecmd_plus_hooks(UPPERCASE_HELP)
            paging.result(timeout=5)
        assert app.stdout is terminal
        assert app._command_toolbar is None
    assert "CMD2 COMMANDS" in destination.read_text(encoding="utf-8")


@pytest.mark.parametrize("handoff", ["suspension", "command"])
def test_standalone_pager_startup_hands_over_the_terminal(toolbar_app, monkeypatch, handoff) -> None:
    """Hold start() just before it returns, while another thread asks for the terminal."""
    app, pipe, output = toolbar_app
    app.use_builtin_pager = True
    started = threading.Event()
    start = command_toolbar.CommandToolbar.start

    def hold_start(display):
        assert not display.app.is_running
        start(display)
        if not started.is_set():
            started.set()
            display.pager_close_requested.wait(5)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", hold_start)
    with mock.patch("subprocess.Popen") as external, ThreadPoolExecutor() as executor:
        paging = executor.submit(page_alone, app, pipe, monkeypatch, LONG_OUTPUT)
        assert started.wait(5)
        with app.suspend_bottom_toolbar() if handoff == "suspension" else app._command_toolbar_context():
            assert app.main_session.app.is_running is (handoff == "command")
            assert (app._command_toolbar is not None) is (handoff == "command")
            # Deliver the text before handing over the terminal, without starting another input reader.
            assert paging.result(timeout=5) == []
            assert LONG_OUTPUT + "\n" in output.getvalue()
            external.assert_not_called()
    assert not app._command_toolbar_disabled
    assert not app.main_session.app.is_running


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_builtin_pager_gives_way_when_input_ends_before_its_first_frame(monkeypatch, display) -> None:
    """Input which ends while the pager is open ends the display, and the pager with it, as if a reader had closed it.

    Before the pager is drawn, nothing has been shown, and the text is shown another way.
    """
    with create_pipe_input() as pipe:
        stream = Terminal()
        output = Vt100_Output(stream, lambda: Size(rows=24, columns=80), enable_cpr=False)
        with create_app_session(input=pipe, output=output):
            app = Cmd(allow_cli_args=False)
            app.stdout = stream
            app.use_builtin_pager = True
            app.pager = "cmd2-no-such-pager-program"
            app._unrunnable_pagers.add(app.pager)
            monkeypatch.setattr(app, "stdin", Terminal())
            monkeypatch.setenv("TERM", "xterm")
            app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar="STATUS")
            # A display draws its first frame at once, and every other one no sooner than this after the last.
            app.main_session.app.min_redraw_interval = 60
            call_in_ui = command_toolbar.CommandToolbar._call_in_ui

            def end_input_once_the_pager_is_entered(toolbar, func):
                result = call_in_ui(toolbar, func)
                if getattr(func, "__name__", None) == "enter":
                    pipe.close()
                return result

            monkeypatch.setattr(command_toolbar.CommandToolbar, "_call_in_ui", end_input_once_the_pager_is_entered)
            with app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext():
                app.ppaged(LONG_OUTPUT)
    assert LONG_OUTPUT + "\n" in stream.getvalue()


def test_standalone_pager_cannot_start_while_command_toolbar_is_starting(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app
    display = command_toolbar.CommandToolbar(app, stream=app.stdout)
    start = command_toolbar.CommandToolbar.start
    results = []

    def start_toolbar(toolbar):
        if toolbar is not display:
            with ThreadPoolExecutor() as executor:
                results.append(executor.submit(app._page_on_own_display, display, "short", chop=False).result(timeout=5))
        start(toolbar)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", start_toolbar)
    with app._command_toolbar_context():
        assert results == [False]
        assert app.main_session.app.is_running


def test_builtin_pager_gets_no_second_display_while_one_starts(plain_app, monkeypatch) -> None:
    """A display is the pager's from before it starts, which is before it is the application's command toolbar."""
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    holding = threading.Event()
    release = threading.Event()
    start = command_toolbar.CommandToolbar.start

    def hold_start(display):
        holding.set()
        assert release.wait(5)
        start(display)

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", hold_start)
    with ThreadPoolExecutor() as executor:
        paging = executor.submit(page_alone, app, pipe, monkeypatch, LONG_OUTPUT)
        assert holding.wait(5)
        try:
            assert app._command_toolbar is None
            assert not app._can_start_pager_display()
        finally:
            release.set()
        # However long the display takes to start, page_alone() closes the pager once it opens. A time limit here would
        # stop nothing, since leaving the executor waits for it.
        assert paging.result()


def returns_within(seconds: float, func) -> bool:
    """Call func on a daemon thread, and say whether it returned in time, so that a hang fails without hanging the tests."""
    call: Future[None] = Future()

    def run():
        try:
            func()
        except BaseException as exc:  # noqa: BLE001
            call.set_exception(exc)
        else:
            call.set_result(None)

    threading.Thread(target=run, daemon=True).start()
    try:
        call.result(timeout=seconds)
    except FutureTimeoutError:
        return False
    return True


def test_display_thread_is_known_in_what_other_threads_ask_of_it(toolbar_app) -> None:
    """The pager measures the toolbar through _call_in_ui(), whose callback runs in a copy of the caller's context."""
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        assert app._command_toolbar._call_in_ui(command_toolbar.on_display_thread)
        assert not command_toolbar.on_display_thread()


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_toolbar_callback_can_run_a_command_while_its_display_runs(toolbar_app, monkeypatch, capsys, display) -> None:
    """The callback runs on the display's own thread, which has to keep running for the display to start or close."""
    app, pipe, output = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    commands = []

    def toolbar_text():
        commands.append(PyBridge(app)("history"))
        return "STATUS"

    def quit_pager(ui):
        if shows_pager(ui):
            send_keys(app, pipe, "q")

    def run():
        if display == "command toolbar":
            with app._command_toolbar_context():
                app.poutput("in command")
        else:
            app.ppaged(LONG_OUTPUT)

    app.main_session.bottom_toolbar = toolbar_text
    app.main_session.app.after_render += quit_pager
    try:
        # The command suspends the toolbar as it runs, on the display's own thread, where that hides nothing. So the
        # display carries on, and its pager is closed by a key.
        with mock.patch("subprocess.Popen") as external:
            assert returns_within(30, run)
    finally:
        app.main_session.app.after_render -= quit_pager
    assert commands
    assert [result.stderr for result in commands] == [""] * len(commands)
    assert app.stdout is output
    assert not app.main_session.app.is_running
    external.assert_not_called()
    assert capsys.readouterr().err == ""


def test_standalone_pager_failure_lasts_for_one_command(toolbar_app, monkeypatch, capsys) -> None:
    app, pipe, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")

    def toolbar_text():
        if shows_pager(app.main_session.app):
            raise ValueError("broken toolbar")
        return "STATUS"

    def command(statement):
        app.ppaged(LONG_OUTPUT)
        app.ppaged(LONG_OUTPUT)
        return False

    app.main_session.bottom_toolbar = toolbar_text
    monkeypatch.setattr(app, "do_twice", command, raising=False)
    with mock.patch("subprocess.Popen") as external:
        external.return_value.returncode = 0
        app.onecmd_plus_hooks("twice")
        assert external.call_count == 2
    assert capsys.readouterr().err.count("broken toolbar") == 1
    app.main_session.bottom_toolbar = "STATUS"
    assert page_alone(app, pipe, monkeypatch, LONG_OUTPUT)


def test_toolbar_failure_does_not_outlast_its_command_when_another_overlaps_it(plain_app, monkeypatch) -> None:
    """Whether a command's toolbar failed is that command's own, and is forgotten once no command runs."""
    app, _, _ = plain_app
    failed, overlapped, ended = threading.Event(), threading.Event(), threading.Event()
    can_start = {}

    def do_fail(_) -> None:
        app._pager_failure.in_command = True
        can_start["command which failed"] = app._can_start_pager_display()
        failed.set()
        assert overlapped.wait(5)

    def do_overlap(_) -> None:
        can_start["command beside it"] = app._can_start_pager_display()
        overlapped.set()
        assert ended.wait(5)

    monkeypatch.setattr(app, "do_fail", do_fail, raising=False)
    monkeypatch.setattr(app, "do_overlap", do_overlap, raising=False)
    with ThreadPoolExecutor() as executor:
        command = executor.submit(app.onecmd_plus_hooks, "fail")
        command.add_done_callback(lambda _: ended.set())
        assert failed.wait(5)
        app.onecmd_plus_hooks("overlap")
        command.result(timeout=5)
    assert can_start == {"command which failed": False, "command beside it": True}
    assert app._can_start_pager_display()


def test_builtin_pager_shows_the_toolbar_where_the_command_loop_is_not_displaying_it(toolbar_app, monkeypatch) -> None:
    """A command run outside the command loop has no toolbar, and its pager is given a display which draws one."""
    app, pipe, _ = toolbar_app
    app.use_builtin_pager = True
    bottoms = []

    def observe(ui):
        if shows_pager(ui):
            screen, size = ui.renderer._last_screen, ui.renderer._last_size
            bottoms.append("".join(screen.data_buffer[size.rows - 1][column].char for column in range(6)))

    app.main_session.app.after_render += observe
    with mock.patch("subprocess.Popen") as external:
        assert all(page_alone(app, pipe, monkeypatch, LONG_OUTPUT))
        external.assert_not_called()
    assert bottoms
    assert set(bottoms) == {"STATUS"}
    assert app._command_toolbar is None


@TERMINAL_WIDTHS
def test_builtin_pager_with_a_display_of_its_own_is_given_output_rendered_for_the_columns_it_shows(
    plain_app, monkeypatch, legacy, rich_columns, pager_columns
) -> None:
    app, _, _ = plain_app
    page_full_width_table(app, monkeypatch, legacy=legacy, rich_columns=rich_columns, pager_columns=pager_columns)
    with mock.patch.object(command_toolbar.CommandToolbar, "page") as page:
        app.ppaged(full_width_table(100))
    page.assert_called_once()
    lines = su.strip_style(page.call_args.args[0]).splitlines()
    assert {su.str_width(line) for line in lines} == {pager_columns - 1}


def external_pager_only(app, monkeypatch, term: str = "xterm") -> None:
    """Page long output where the built-in pager is asked for, and require that only the external one is started."""
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", term)
    with (
        mock.patch.object(command_toolbar.CommandToolbar, "start") as start,
        mock.patch("subprocess.Popen") as external,
    ):
        app.ppaged(LONG_OUTPUT)
    start.assert_not_called()
    external.assert_called_once()


def test_builtin_pager_is_given_no_display_when_it_is_turned_off(plain_app, monkeypatch) -> None:
    app, _, _ = plain_app
    app.use_builtin_pager = False
    external_pager_only(app, monkeypatch)


def test_builtin_pager_is_given_no_display_without_a_terminal_to_read_keys_from(monkeypatch) -> None:
    """A session which reads no terminal, as one whose input is redirected does, has nothing to close a pager with."""
    app = Cmd(allow_cli_args=False, stdin=io.StringIO())
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdout", Terminal())
    assert not app._is_tty_session(app.main_session)
    external_pager_only(app, monkeypatch)


def test_builtin_pager_is_given_no_display_while_the_prompt_has_the_terminal(plain_app, monkeypatch) -> None:
    """Output paged from another thread while the prompt is waiting cannot have the prompt's own application."""
    app, _, _ = plain_app
    app.use_builtin_pager = True
    monkeypatch.setattr(type(app.main_session.app), "is_running", mock.PropertyMock(return_value=True))
    external_pager_only(app, monkeypatch)


@pytest.mark.parametrize("method", ["read_input", "read_secret", "select"])
def test_builtin_pager_leaves_the_terminal_to_secondary_prompts(plain_app, monkeypatch, method) -> None:
    """Another thread must not start a display on the input of the pending prompt."""
    app, _, _ = plain_app
    app.use_builtin_pager = True

    def prompt(*args, **kwargs):
        with ThreadPoolExecutor() as executor:
            executor.submit(external_pager_only, app, monkeypatch).result()
        return 0 if method == "select" else "answer"

    with mock.patch.object(PromptSession, "prompt", prompt), mock.patch("cmd2.cmd2.choice", prompt):
        if method == "select":
            assert app.select(["answer"]) == "answer"
        else:
            assert getattr(app, method)() == "answer"


def test_builtin_pager_respects_nested_suspensions_without_a_toolbar(plain_app, monkeypatch) -> None:
    app, pipe, _ = plain_app
    app.use_builtin_pager = True
    with app.suspend_bottom_toolbar():
        with app.suspend_bottom_toolbar():
            external_pager_only(app, monkeypatch)
        external_pager_only(app, monkeypatch)
    assert page_alone(app, pipe, monkeypatch, LONG_OUTPUT)


def test_builtin_pager_checks_for_suspension_again_after_rendering(plain_app, monkeypatch) -> None:
    app, _, _ = plain_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")

    class SuspendWhileRendering:
        def __rich_console__(self, console, options):
            stack.enter_context(app.suspend_bottom_toolbar())
            yield "already rendered"

    with contextlib.ExitStack() as stack, mock.patch("subprocess.Popen") as external:
        app.ppaged(SuspendWhileRendering())
    external.return_value.communicate.assert_called_once_with(b"already rendered\n")


@pytest.mark.parametrize("held_by", ["redirected command", "command it runs", "application"])
@pytest.mark.parametrize(
    ("builtin", "pager"), [(True, "runs"), (True, "known not to run"), (True, "fails to start"), (False, "fails to start")]
)
def test_paged_output_keeps_its_stream_when_another_command_redirects_while_it_renders(
    plain_app, monkeypatch, tmp_path, builtin, pager, held_by
) -> None:
    """A redirection which begins while ppaged() renders gets none of its output, and keeps the pager's display away.

    A command run by the redirected one does not redirect, though its output goes to the same file. An application can also
    replace self.stdout itself.
    """
    app, _, output = plain_app
    app.use_builtin_pager = builtin
    app.pager = "cmd2-no-such-pager-program"
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    if pager == "known not to run":
        app._unrunnable_pagers.add(app.pager)
    rendering, redirected, paged = threading.Event(), threading.Event(), threading.Event()

    class RenderedWhileRedirecting:
        def __rich_console__(self, console, options):
            rendering.set()
            assert redirected.wait(5)
            yield "paged"

    def do_hold(_) -> None:
        app.poutput("redirected")
        redirected.set()
        assert paged.wait(5)

    def page() -> None:
        try:
            app.ppaged(RenderedWhileRedirecting())
        finally:
            paged.set()

    monkeypatch.setattr(app, "do_hold", do_hold, raising=False)
    monkeypatch.setattr(app, "do_run_hold", lambda _: app.onecmd_plus_hooks("hold"), raising=False)
    command = "run_hold" if held_by == "command it runs" else "hold"
    redirection = tmp_path / "redirected.txt"
    with mock.patch("subprocess.Popen") as external:
        external.return_value.returncode = 0 if pager == "runs" else 127
        pager_thread = threading.Thread(target=page)
        pager_thread.start()
        # ppaged() was called before the redirection was set up.
        assert rendering.wait(5)
        if held_by == "application":
            app.stdout = io.StringIO()
            app.onecmd_plus_hooks(command)
            held, app.stdout = app.stdout.getvalue(), output
        else:
            app.onecmd_plus_hooks(f"{command} > {redirection}")
            held = redirection.read_text()
        pager_thread.join(5)
    assert held == "redirected\n"
    assert app.stdout is output
    if pager == "known not to run":
        external.assert_not_called()
    else:
        assert external.call_args.kwargs["stdout"] is output
        external.return_value.communicate.assert_called_once_with(b"paged\n")
    assert output.getvalue() == ("" if pager == "runs" else "paged\n")


@pytest.mark.parametrize(
    "unpaged_since",
    ["windows more", "pager is known not to run", "pager fails to start", "pager fails to start, and no other is used"],
)
def test_paged_output_goes_above_a_toolbar_which_started_while_it_rendered(toolbar_app, monkeypatch, unpaged_since) -> None:
    """The toolbar wraps the stream which ppaged() found. Text written to that one itself would be drawn over."""
    app, _, output = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    app.pager = "more" if unpaged_since == "windows more" else "cmd2-no-such-pager-program"
    if unpaged_since == "windows more":
        monkeypatch.setattr(cmd2.cmd2, "sys", WindowsSys())
    elif unpaged_since == "pager is known not to run":
        app._unrunnable_pagers.add(app.pager)
    if unpaged_since in ("windows more", "pager fails to start, and no other is used"):
        app.use_builtin_pager = False
    rendering, started = threading.Event(), threading.Event()
    writers = []
    write = output.write

    def note_writer(text: str) -> int:
        if "caf" in text:
            writers.append(threading.current_thread())
        return write(text)

    monkeypatch.setattr(output, "write", note_writer)

    class RenderedAsTheToolbarStarts:
        def __rich_console__(self, console, options):
            rendering.set()
            assert started.wait(5)
            yield "caf\N{LATIN SMALL LETTER E WITH ACUTE}"

    with mock.patch("subprocess.Popen") as external, ThreadPoolExecutor() as executor:
        external.return_value.returncode = 127
        paging = executor.submit(app.ppaged, RenderedAsTheToolbarStarts())
        assert rendering.wait(5)
        with app._command_toolbar_context():
            assert app._command_toolbar is not None
            started.set()
            paging.result(timeout=5)
    # The toolbar's thread writes what goes above it.
    assert [thread.name for thread in writers] == ["cmd2-toolbar"]
    assert "caf\N{LATIN SMALL LETTER E WITH ACUTE}\n" in output.getvalue()


def test_paged_output_goes_above_a_toolbar_only_on_the_terminal_it_is_for(toolbar_app) -> None:
    app, _, output = toolbar_app
    other = Terminal()
    with app._command_toolbar_context():
        assert app._beside_toolbar(output) is app.stdout
        assert app._beside_toolbar(other) is other
    assert app._beside_toolbar(output) is output


def test_builtin_pager_is_given_no_display_in_a_dumb_terminal(plain_app, monkeypatch) -> None:
    """A terminal which prompt-toolkit takes for a dumb one cannot follow the cursor movement which the pager draws with."""
    app, pipe, _ = plain_app
    # As cmd2 makes its session where its stdout is sys.stdout, with no output of its own.
    app.main_session = PromptSession(input=pipe)
    app.use_builtin_pager = True
    external_pager_only(app, monkeypatch, term="dumb")


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_output_paged_by_the_thread_which_draws_a_display_is_not_shown_there(paging_app, monkeypatch) -> None:
    """That thread would wait for itself. Such output can come from get_bottom_toolbar(), which is not to page any."""
    app, pipe, _ = paging_app
    with mock.patch("subprocess.Popen") as external, background_pager(app, pipe, monkeypatch) as paging:
        display = app._command_toolbar
        external.return_value.wait.return_value = 0
        with mock.patch.object(display, "page", side_effect=AssertionError("It would wait for itself")):
            display._call_in_ui(lambda: app.ppaged("done"))
        external.assert_called_once()
        send_keys(app, pipe, "q")
        paging.result(timeout=5)


def test_command_toolbar_does_not_start_while_the_terminal_is_lent_out(toolbar_app) -> None:
    """A suspension held elsewhere, as by PyBridge on another thread, keeps the next command's toolbar off the terminal."""
    app, _, _ = toolbar_app
    with app.suspend_bottom_toolbar(), mock.patch.object(command_toolbar.CommandToolbar, "start") as start:
        assert app._start_command_toolbar() is None
    start.assert_not_called()
    assert not app._command_toolbar_starting
    assert not app._command_toolbar_disabled


def test_command_toolbar_waits_for_a_capture_on_another_thread_to_end(toolbar_app, monkeypatch) -> None:
    """The toolbar is for the whole command, which another thread's short capture as it begins is not to do without.

    The toolbar would replace the streams which are captured, so it starts once that has ended.
    """
    app, _, _ = toolbar_app
    held, go_on = threading.Event(), threading.Event()

    def do_hold(_: object) -> None:
        held.set()
        assert go_on.wait(5)

    monkeypatch.setattr(app, "do_hold", do_hold, raising=False)
    wait_for = app._pager_condition.wait_for
    limits = []

    def wait_and_let_it_end(predicate, timeout=None) -> bool:
        if timeout in (None, command_toolbar._SHUTDOWN_TIMEOUT):
            return wait_for(predicate, timeout)
        limits.append(timeout)
        go_on.set()
        # The end of the capture is what ends the wait
        began = time.monotonic()
        ended = wait_for(predicate, 5)
        assert time.monotonic() - began < 4
        return ended

    monkeypatch.setattr(app._pager_condition, "wait_for", wait_and_let_it_end)
    with ThreadPoolExecutor() as executor:
        capturing = executor.submit(PyBridge(app), "hold")
        try:
            assert held.wait(5)
            with app._command_toolbar_context():
                assert app._command_toolbar is not None
                assert not isinstance(app.stdout.original, StdSim)
        finally:
            go_on.set()
        capturing.result(timeout=5)
    assert limits == [0.1]


def test_command_does_not_wait_long_for_a_capture_on_another_thread(toolbar_app) -> None:
    """One which takes longer has the command go without a toolbar, not without its output."""
    app, _, _ = toolbar_app
    suspended, go_on = threading.Event(), threading.Event()

    def suspend() -> None:
        with app.suspend_bottom_toolbar():
            suspended.set()
            assert go_on.wait(5)

    with ThreadPoolExecutor() as executor:
        suspending = executor.submit(suspend)
        try:
            assert suspended.wait(5)
            with app._command_toolbar_context():
                assert not suspending.done()
                assert app._command_toolbar is None
        finally:
            go_on.set()
        suspending.result(timeout=5)


class SuspendingTerminal(Terminal):
    """A terminal stream which has the toolbar step aside for each write, as one sharing the terminal with other UI might."""

    def __init__(self, app: Cmd) -> None:
        super().__init__()
        self.app = app

    def write(self, text: str) -> int:
        with self.app.suspend_bottom_toolbar():
            return super().write(text)


@pytest.mark.parametrize(("app_fixture", "grows"), [("plain_app", False), ("toolbar_app", False), ("toolbar_app", True)])
def test_builtin_pager_writes_to_a_stream_which_suspends_the_toolbar(request, monkeypatch, app_fixture, grows) -> None:
    """The thread which reserved the terminal for a display of its own cannot wait for itself to give it up.

    It writes output which fits at once, or when the display it started for the pager stops, if the terminal grew.
    """
    app, _, _ = request.getfixturevalue(app_fixture)
    app.use_builtin_pager = True
    stream = SuspendingTerminal(app)
    app.stdout = stream
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    text = "x" * 40 if grows else "short"
    if grows:
        terminal = app.main_session.output
        terminal.size = Size(rows=24, columns=30)
        start = command_toolbar.CommandToolbar.start

        def widen(display):
            start(display)
            terminal.size = Size(rows=24, columns=80)

        monkeypatch.setattr(command_toolbar.CommandToolbar, "start", widen)
    assert returns_within(5, lambda: app.ppaged(text, chop=True))
    assert stream.getvalue() == text + "\n"
    assert app._pager_display is None


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_display_draws_on_a_stream_which_suspends_the_toolbar(monkeypatch, capsys, display) -> None:
    """A display cannot step aside on its own thread, where it would wait for itself to stop, so it draws on.

    The main prompt's terminal is the stream which self.stdout is here, and the display writes to it as the pager opens.
    """
    size = Size(rows=24, columns=80)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        app = Cmd(allow_cli_args=False)
        stream = SuspendingTerminal(app)
        app.stdout = stream
        app.use_builtin_pager = True
        output = Vt100_Output(stream, lambda: size, enable_cpr=False)
        toolbar = "STATUS" if display == "command toolbar" else None
        app.main_session = PromptSession(input=pipe, output=output, bottom_toolbar=toolbar)
        frames: list[bool] = []

        def page() -> None:
            with app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext():
                frames.extend(page_alone(app, pipe, monkeypatch, LONG_OUTPUT))

        with mock.patch("subprocess.Popen") as external:
            # Long enough for a first frame on a busy machine, so that only a display which waits for itself fails.
            assert returns_within(30, page)
        external.assert_not_called()
    assert frames
    assert "row 000" in stream.getvalue()
    assert capsys.readouterr().err == ""


def test_command_toolbar_reports_its_failure_to_a_stream_which_suspends_it(toolbar_app, monkeypatch) -> None:
    """The thread starting the command toolbar holds the terminal while it reports why the toolbar could not start."""
    app, _, _ = toolbar_app
    stream = SuspendingTerminal(app)
    monkeypatch.setattr(sys, "stderr", stream)
    with mock.patch.object(command_toolbar.CommandToolbar, "start", side_effect=RuntimeError("no display")):
        assert returns_within(5, app._start_command_toolbar)
    assert "Disabling the bottom toolbar during commands" in stream.getvalue()
    assert not app._command_toolbar_starting


def test_thread_which_paged_on_a_display_of_its_own_waits_for_the_command_toolbar_to_start(toolbar_app, monkeypatch) -> None:
    """A thread holds a display's reservation until the display closes, and then waits for the terminal as any other."""
    app, pipe, _ = toolbar_app
    app.use_builtin_pager = True
    assert page_alone(app, pipe, monkeypatch, LONG_OUTPUT)
    holding, release, done = threading.Event(), threading.Event(), threading.Event()
    start = command_toolbar.CommandToolbar.start

    def hold_start(toolbar):
        holding.set()
        assert release.wait(5)
        start(toolbar)

    def run_command() -> None:
        with app._command_toolbar_context():
            assert done.wait(5)

    def release_once_suspending() -> None:
        deadline = time.monotonic() + 5
        while not app._toolbar_suspensions and time.monotonic() < deadline:
            time.sleep(0.001)
        # Long enough for a suspension which does not wait to have taken the terminal by then.
        time.sleep(0.05)
        release.set()

    monkeypatch.setattr(command_toolbar.CommandToolbar, "start", hold_start)
    with ThreadPoolExecutor() as executor:
        command = executor.submit(run_command)
        try:
            assert holding.wait(5)
            executor.submit(release_once_suspending)
            with app._suspend_pager_display():
                assert app._command_toolbar_starting is None
                assert app._command_toolbar is not None
        finally:
            release.set()
            done.set()
            command.result(timeout=5)
    assert app._command_toolbar is None


def test_builtin_pager_is_given_no_display_while_the_toolbar_is_suspended(toolbar_app, monkeypatch) -> None:
    """A command which has the toolbar step aside has the terminal for something else, and pages as before."""
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    with app._command_toolbar_context(), app.suspend_bottom_toolbar():
        start = mock.patch.object(command_toolbar.CommandToolbar, "start")
        monkeypatch.setattr(app, "stdin", Terminal())
        monkeypatch.setenv("TERM", "xterm")
        with start as started, mock.patch("subprocess.Popen") as external:
            app.ppaged(LONG_OUTPUT)
        started.assert_not_called()
        external.assert_called_once()


@pytest.mark.parametrize("fails", ["__init__", "get_size", "start"])
def test_builtin_pager_gives_way_when_its_display_cannot_start(plain_app, monkeypatch, capsys, fails) -> None:
    """The output is paged with the external pager, the reason is given once, and the display is not tried again."""
    app, _, _ = plain_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    target = app.main_session.output if fails == "get_size" else command_toolbar.CommandToolbar
    with (
        mock.patch.object(target, fails, side_effect=RuntimeError("no display")) as failed,
        mock.patch("subprocess.Popen") as external,
    ):
        app.ppaged(LONG_OUTPUT)
        app.ppaged(LONG_OUTPUT)
    failed.assert_called_once()
    assert external.call_count == 2
    assert capsys.readouterr().err.count("no display") == 1
    assert app._command_toolbar is None
    assert not app.main_session.app.is_running


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
def test_standalone_pager_restores_the_terminal_and_propagates_unrelated_errors(plain_app, monkeypatch, error) -> None:
    app, _, output = plain_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    with (
        mock.patch.object(command_toolbar.CommandToolbar, "_page", side_effect=error),
        mock.patch("subprocess.Popen") as external,
        pytest.raises(error),
    ):
        app.ppaged(LONG_OUTPUT)
    external.assert_not_called()
    assert app._command_toolbar is None
    assert app.stdout is output
    assert not app.main_session.app.is_running


def test_builtin_pager_is_used_after_the_external_pager_could_not_be_run(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    # The external pager is what pages outside the command loop, and one the shell could not run there is not
    # tried again. That says nothing about the built-in pager, which runs no program.
    app._unrunnable_pagers.add(app.pager)
    with (
        mock.patch.object(command_toolbar.CommandToolbar, "page") as page,
        mock.patch("subprocess.Popen") as external,
        app._command_toolbar_context(),
    ):
        app.ppaged("row\n" * 200)
    page.assert_called_once()
    external.assert_not_called()


@pytest.mark.parametrize("frame", [1, 2])
@pytest.mark.parametrize("error", [ValueError, EOFError])
def test_builtin_pager_output_survives_a_toolbar_which_fails_while_paging(
    toolbar_app, monkeypatch, capsys, error, frame
) -> None:
    """A toolbar callback which raises while output is paged stops the toolbar, and not the command.

    The built-in pager is drawn by the toolbar's display, so it closes with it. What it was showing
    is then paged the way it is where no toolbar is running. That is whether the callback raises as
    the pager is first drawn or after, and if it raises EOFError, which is not the terminal's input ending.
    """
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    prompt_layout = app.main_session.app.layout
    pager_frames = 0

    def toolbar_text():
        nonlocal pager_frames
        if app.main_session.app.full_screen:
            pager_frames += 1
            if pager_frames == frame:
                raise error("broken toolbar")
            app.main_session.app.invalidate()
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar_text
    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
        external.return_value.returncode = 0
        app.ppaged("\n".join(f"row {i:03d}" for i in range(100)))
        assert not app._command_toolbar.is_active
        assert not app.main_session.app.full_screen
        assert not app.main_session.app.renderer.full_screen
        app.poutput("the command carries on")

    external.assert_called_once()
    (paged,) = external.return_value.communicate.call_args.args
    assert b"row 000" in paged
    assert b"row 099" in paged
    err = capsys.readouterr().err
    assert err.count("Bottom toolbar stopped after an error") == 1
    assert "broken toolbar" in err
    assert "Traceback" not in err
    assert app.main_session.app.layout is prompt_layout


def test_builtin_pager_gets_no_display_of_its_own_after_the_command_toolbar_failed(toolbar_app, monkeypatch, capsys) -> None:
    """The rest of the command goes without the toolbar, which a display of the pager's own would show and fail on again."""
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")

    def toolbar_text():
        if app.main_session.app.full_screen:
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar_text
    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
        external.return_value.returncode = 0
        app.ppaged(LONG_OUTPUT)
        with mock.patch.object(command_toolbar.CommandToolbar, "start") as start:
            app.ppaged(LONG_OUTPUT)
        start.assert_not_called()
    assert external.call_count == 2
    assert capsys.readouterr().err.count("Bottom toolbar stopped after an error") == 1


@pytest.mark.parametrize(
    ("runnable", "status"),
    [(True, 0), (False, 0), (True, 127)],
    ids=["an external pager", "no external pager", "an external pager which turns out not to run"],
)
def test_builtin_pager_output_is_not_rendered_again_when_the_toolbar_fails_while_paging(
    toolbar_app, monkeypatch, capsys, runnable, status
) -> None:
    """What the built-in pager was showing goes on as it was rendered, since rendering it again can give something else.

    It goes to the external pager, or to the terminal if that pager is known not to run, or is found not to.
    """
    app, _, terminal = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    # What a POSIX shell says of a pager it cannot find. On Windows that is told by looking for the program.
    monkeypatch.setattr(app, "_pager_failed_to_start", lambda _command, returncode: returncode == 127)
    if not runnable:
        app._unrunnable_pagers.add(app.pager)

    def toolbar_text():
        if app.main_session.app.full_screen:
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar_text
    rows = [f"row {i:03d}" for i in range(100)]
    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
        external.return_value.returncode = status
        app.ppaged(RendersOnce(*rows))
        assert not app._command_toolbar.is_active

    if runnable:
        external.assert_called_once()
        (paged,) = external.return_value.communicate.call_args.args
        assert paged.decode().splitlines() == rows
    else:
        external.assert_not_called()
    if status or not runnable:
        assert app.pager in app._unrunnable_pagers
        written = terminal.getvalue()
        assert written[written.index("row 000") :].splitlines()[: len(rows)] == rows
    err = capsys.readouterr().err
    assert err.count("Bottom toolbar stopped after an error") == 1


def test_builtin_pager_output_survives_a_toolbar_which_failed_before_paging(toolbar_app, monkeypatch, capsys) -> None:
    """A toolbar which stops while the output is being made ready is not there to page it.

    ppaged() finds the toolbar running, and then renders what it was given, which takes a while
    for a large output. The toolbar's callback can raise in that time.
    """
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    broken = threading.Event()

    def toolbar_text():
        if broken.is_set():
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar_text
    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
        toolbar = app._command_toolbar
        columns = toolbar.pager_columns()

        def stop_the_toolbar() -> int:
            # ppaged() asks for this after it has found the toolbar running, and before it renders.
            broken.set()
            toolbar._thread.join(timeout=5)
            assert not toolbar._thread.is_alive()
            return columns

        monkeypatch.setattr(toolbar, "pager_columns", stop_the_toolbar)
        external.return_value.returncode = 0
        app.ppaged("\n".join(f"row {i:03d}" for i in range(100)))
        app.poutput("the command carries on")

    external.assert_called_once()
    (paged,) = external.return_value.communicate.call_args.args
    assert b"row 000" in paged
    assert b"row 099" in paged
    err = capsys.readouterr().err
    assert err.count("Bottom toolbar stopped after an error") == 1
    assert "broken toolbar" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("error", [ValueError, EOFError])
def test_builtin_pager_output_survives_a_toolbar_which_fails_as_it_is_measured(
    toolbar_app, monkeypatch, capsys, error
) -> None:
    """page() measures the toolbar to know how many rows are left for the text, which can call the toolbar's callback.

    A callback which raises then ends the display, as one which raises for a frame does. The command is not
    ended by it, and what it has to show goes on some other way. An EOFError is reported as any other error is.
    """
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    rows = [f"row {i:03d}" for i in range(100)]
    with mock.patch("subprocess.Popen") as external, app._command_toolbar_context():
        toolbar = app._command_toolbar
        call_in_ui = toolbar._call_in_ui
        measure = toolbar.toolbar.preferred_height
        measuring = False

        def call_measuring(func):
            def measured():
                nonlocal measuring
                measuring = True
                try:
                    return func()
                finally:
                    measuring = False

            return call_in_ui(measured)

        def preferred_height(*args):
            # Only for page(), and not for the frames the display goes on drawing in the meantime.
            if measuring:
                raise error("broken toolbar")
            return measure(*args)

        monkeypatch.setattr(toolbar, "_call_in_ui", call_measuring)
        monkeypatch.setattr(toolbar.toolbar, "preferred_height", preferred_height)
        external.return_value.returncode = 0
        app.ppaged(RendersOnce(*rows))
        assert not toolbar.is_active
        app.poutput("the command carries on")

    external.assert_called_once()
    (paged,) = external.return_value.communicate.call_args.args
    assert paged.decode().splitlines() == rows
    err = capsys.readouterr().err
    assert err.count("Bottom toolbar stopped after an error") == 1
    assert "broken toolbar" in err
    assert "Traceback" not in err


def test_builtin_pager_gives_way_when_the_toolbar_stops_as_it_is_asked_to_page(toolbar_app, capsys) -> None:
    """The first thing page() asks of the toolbar's display is how many rows the toolbar takes."""
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        loop = toolbar.app.loop
        schedule = loop.call_soon_threadsafe
        failed = threading.Event()

        def die(*args, **kwargs):
            # The display stops instead of answering. Only the request made here, on the command's
            # thread, is dropped: asyncio uses call_soon_threadsafe from threads of its own.
            if not failed.is_set() and threading.current_thread() is threading.main_thread():
                failed.set()
                schedule(lambda: toolbar.app.exit(exception=ValueError("broken display")))
                return None
            return schedule(*args, **kwargs)

        with mock.patch.object(loop, "call_soon_threadsafe", side_effect=die):
            assert toolbar.page("line\n" * 100, chop=False) is False
        assert failed.is_set()

    assert "broken display" in capsys.readouterr().err


def test_command_toolbar_ui_call_after_display_failed(toolbar_app, capsys) -> None:
    """A display which an error stopped says so to whoever asks it for anything afterwards."""
    app, _, _ = toolbar_app
    broken = threading.Event()

    def toolbar_text():
        if broken.is_set():
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar_text
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        broken.set()
        toolbar._thread.join(timeout=5)
        assert toolbar.app.loop is None
        with pytest.raises(ValueError, match="broken toolbar") as raised:
            toolbar._call_in_ui(lambda: None)
        assert raised.value is toolbar._error

    assert "broken toolbar" in capsys.readouterr().err


def test_builtin_pager_gives_way_when_the_toolbar_stops_between_being_found_and_being_asked(toolbar_app, capsys) -> None:
    """A display which an error stops closes its loop, which a thread can have found open a moment before."""
    app, _, _ = toolbar_app
    broken = threading.Event()

    def toolbar_text():
        if broken.is_set():
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar_text
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        loop = toolbar.app.loop
        broken.set()
        toolbar._thread.join(timeout=5)
        assert loop.is_closed()
        with mock.patch.object(toolbar.app, "loop", loop):
            with pytest.raises(ValueError, match="broken toolbar") as raised:
                toolbar._call_in_ui(lambda: None)
            assert raised.value is toolbar._error
            assert toolbar.page("line\n" * 100, chop=False) is False
        # One which stopped for no error of its own has none to tell of.
        toolbar._error = None
        with mock.patch.object(toolbar.app, "loop", loop), pytest.raises(RuntimeError, match="Toolbar is not running"):
            toolbar._call_in_ui(lambda: None)

    assert capsys.readouterr().err.count("Bottom toolbar stopped after an error") == 1


def test_builtin_pager_which_was_closed_has_paged_when_the_toolbar_stops_after_it(toolbar_app, capsys) -> None:
    """Output which its reader has closed the pager on is not to be shown again some other way.

    page() asks the display to put the toolbar's layout back, whether or not closing the pager did. A
    display which stops before it answers has put nothing back, and has nothing more to say about the output.
    """
    app, pipe, _ = toolbar_app
    broken = threading.Event()

    def toolbar_text():
        if broken.is_set():
            raise ValueError("broken toolbar")
        return "STATUS"

    app.main_session.bottom_toolbar = toolbar_text
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        ui = toolbar.app
        layout = ui.layout
        call_in_ui = toolbar._call_in_ui
        calls = []

        def call(func):
            calls.append(func.__name__)
            if func.__name__ == "enter":
                result = call_in_ui(func)
                send_keys(app, pipe, "q")
                return result
            if func.__name__ == "leave":
                # The pager has been closed, and the toolbar stops before it is asked to put its layout back.
                broken.set()
                toolbar._thread.join(timeout=5)
                assert not toolbar._thread.is_alive()
            return call_in_ui(func)

        with mock.patch.object(toolbar, "_call_in_ui", side_effect=call):
            assert toolbar.page("line\n" * 100, chop=False) is True
        assert calls[-2:] == ["enter", "leave"]
        assert ui.layout is layout
        assert not ui.full_screen

    assert capsys.readouterr().err.count("Bottom toolbar stopped after an error") == 1


def test_builtin_pager_does_not_take_what_interrupts_a_running_toolbar_for_its_stopping(toolbar_app) -> None:
    """Only a display which has stopped is excused from putting the toolbar's layout back."""
    app, pipe, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        call_in_ui = toolbar._call_in_ui

        def call(func):
            if func.__name__ == "enter":
                result = call_in_ui(func)
                send_keys(app, pipe, "q")
                return result
            if func.__name__ == "leave":
                # Ctrl-C, while the command waits for the display to answer.
                raise KeyboardInterrupt
            return call_in_ui(func)

        with mock.patch.object(toolbar, "_call_in_ui", side_effect=call), pytest.raises(KeyboardInterrupt):
            toolbar.page("line\n" * 100, chop=False)
        assert toolbar.is_active


@pytest.mark.parametrize(("supported", "enabled"), [(True, True), (True, False), (False, True)])
def test_builtin_pager_ctrl_z(toolbar_app, supported, enabled) -> None:
    """Ctrl-Z suspends the application from its pager as it does while a command prints."""
    app, pipe, _ = toolbar_app
    app.main_session.enable_suspend = enabled
    ui = app.main_session.app
    suspended = []

    def press(_) -> None:
        if ui.full_screen:
            ui.after_render.remove_handler(press)
            # Both keys are read together, so the pager has handled the first when it closes.
            send_keys(app, pipe, "\x1aq")

    ui.after_render += press
    with (
        mock.patch("cmd2.command_toolbar.suspend_to_background_supported", return_value=supported),
        app._command_toolbar_context(),
        mock.patch.object(ui, "suspend_to_background", side_effect=lambda: suspended.append(True)),
    ):
        assert app._command_toolbar.page("line\n" * 100, chop=False) is True

    assert len(suspended) == (1 if supported and enabled else 0)
    assert get_typeahead(pipe) == []


def test_builtin_pager_says_whether_the_text_was_shown(toolbar_app) -> None:
    app, pipe, _ = toolbar_app

    def close(ui):
        if ui.full_screen:
            send_keys(app, pipe, "q")

    app.main_session.app.after_render += close
    with app._command_toolbar_context():
        assert app._command_toolbar.page("short", chop=False) is True
        assert app._command_toolbar.page("line\n" * 100, chop=False) is True


def test_builtin_pager_text_is_let_go_of_when_it_closes(request, toolbar_app) -> None:
    """A pager's text takes as much memory as the output, and is not kept after the pager closes.

    prompt-toolkit keeps the key bindings it merged for each of the last windows to have had the
    focus. Those of a pager's window lead to the pager, its text, and the styles of each line.
    """
    app, pipe, _ = toolbar_app
    made = []

    class Tracked(command_toolbar.Pager):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            made.extend(weakref.ref(part) for part in (self, self.text.buffer, self._control.styled))

    def close(ui) -> None:
        if ui.full_screen:
            send_keys(app, pipe, "q")

    app.main_session.app.after_render += close
    # What was there before is not gone through for what can be let go of, which takes long after many other tests.
    request.addfinalizer(gc.unfreeze)
    gc.freeze()
    with mock.patch("cmd2.command_toolbar.Pager", Tracked):
        for number in range(3):
            with app._command_toolbar_context():
                assert app._command_toolbar.page(f"output {number}\n" * 100, chop=False) is True
    # The binding for the last key pressed is kept until the application runs again, which is for the next command.
    with app._command_toolbar_context():
        pass
    del Tracked
    gc.collect()

    assert len(made) == 9
    assert [ref() for ref in made] == [None] * 9


LINK = "\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\"


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("\x1b[31mred\x1b[0m \x1b[mplain", "\x1b[31mred\x1b[0m \x1b[mplain"),
        (f"a {LINK} b", f"a {LINK} b"),
        ("a\x1b[2J\x1b[5;5Hb", "ab"),
        ("a\x9b2J\x9b31mb\x1b[0m", "a\x1b[31mb\x1b[0m"),
        ("a\x1bcb\x1b7", "ab"),
        # What follows a sequence which is not ended is not taken for a part of it, but for one character.
        ("a\x1b[5;\x00b", "ab"),
        ("a\x1b[?25lb\x1b[?25h", "ab"),
        (f"a\x1b[{LINK}", f"a{LINK}"),
        ("a\x1b]0;title\x1b\\b\x1b]52;c;aGk=", "ab52;c;aGk="),
        ("a\x1b]8;;x\x9b2J\x1b\\b", "ab"),
        ("nul \x00, so \x0e, del \x7f, dcs \x90, tab\tnext", "nul ^@, so ^N, del ^?, dcs <90>, tab\tnext"),
        ("a\xa0b", "a\xa0b"),
    ],
    ids=[
        "styles",
        "link",
        "csi",
        "c1 csi",
        "other",
        "unended",
        "private",
        "unended link",
        "osc",
        "bad link",
        "characters",
        "space",
    ],
)
@pytest.mark.parametrize("legacy", [False, True], ids=["terminal", "legacy console"])
def test_output_which_fits_is_written_with_nothing_which_controls_the_terminal(
    toolbar_app, monkeypatch, text, written, legacy
) -> None:
    """Output which is paged is drawn, which no sequence in it has a part in. Output which fits was written as it was."""
    app, _, _ = toolbar_app
    monkeypatch.setattr(command_toolbar, "is_legacy_console", lambda _output: legacy)
    with app._command_toolbar_context():
        proxy = mock.Mock(wraps=app.stdout)
        with mock.patch.object(app, "stdout", proxy):
            app._command_toolbar.page(f"{text}\nlast\n", chop=False)
    if legacy:
        written = su.strip_style(written.replace(LINK, "link"))
        assert "\x1b" not in written
    proxy.write.assert_called_once_with(f"{written}\nlast\n")


class WindowsSys:
    """The sys module, except that it says the platform is Windows."""

    platform = "win32"

    def __getattr__(self, name: str) -> object:
        return getattr(sys, name)


def test_builtin_pager_is_given_what_windows_keeps_from_an_external_pager(toolbar_app, monkeypatch) -> None:
    """Two things which ppaged() does on Windows are for an external pager only.

    It strips styles on a legacy console, where an external pager would print them as text. It prints text which is
    not ASCII without paging when the pager is more, which can drop such text. The built-in pager draws styles itself
    and runs no program, so it is given the output as it is.
    """
    app, _, output = toolbar_app
    app.use_builtin_pager = True
    app.pager = app.pager_chop = "more"
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr("rich.console.detect_legacy_windows", lambda: True)
    monkeypatch.setattr(ru, "ALLOW_STYLE", ru.AllowStyle.ALWAYS)
    with (
        mock.patch.object(command_toolbar.CommandToolbar, "page") as page,
        mock.patch("subprocess.Popen") as external,
        app._command_toolbar_context(),
        monkeypatch.context() as windows,
    ):
        # Only ppaged() is told that this is Windows: the change is undone before the toolbar stops.
        windows.setattr(cmd2.cmd2, "sys", WindowsSys())
        app.ppaged(su.stylize("\u6f22\u5b57", Color.GREEN))
    page.assert_called_once()
    paged = page.call_args.args[0]
    assert "\u6f22\u5b57" in paged
    assert "\x1b[" in paged
    external.assert_not_called()
    assert "\u6f22" not in output.getvalue()


def test_external_pager_suspends_shared_application(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app
    app.use_builtin_pager = False
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")

    def external(*args, **kwargs):
        assert not app.main_session.app.is_running
        assert app.main_session.app.layout is app.main_session.layout
        return mock.Mock()

    with mock.patch("subprocess.Popen", side_effect=external), app._command_toolbar_context():
        app.ppaged("external pager")
        assert app._command_toolbar.is_active


def written_by_resized_pager(monkeypatch, display: str = "command toolbar") -> tuple[str, str, Vt100_Output]:
    """Return what a pager 24 rows high writes to its own screen, before and after one resize, and the output it writes to.

    :param display: "command toolbar" to page on the command toolbar's display, or "pager" to page on a display started
                    for the pager, whose own frames are drawn on the pager's screen as well
    """
    stream = Terminal()
    before_resize: list[str] = []
    entered, resized, returned = threading.Event(), threading.Event(), threading.Event()
    with create_pipe_input() as pipe:
        terminal = Vt100_Output(stream, lambda: Size(rows=24, columns=80), enable_cpr=False)
        with create_app_session(input=pipe, output=terminal):
            app = Cmd(allow_cli_args=False)
            app.stdout = stream
            app.use_builtin_pager = True
            monkeypatch.setattr(app, "stdin", Terminal())
            monkeypatch.setenv("TERM", "xterm")
            app.main_session = PromptSession(input=pipe, output=terminal, bottom_toolbar="STATUS", refresh_interval=0.01)
            ui = app.main_session.app

            def resize() -> None:
                before_resize.append(stream.getvalue())
                ui._on_resize()
                resized.set()

            def interact() -> None:
                try:
                    assert wait_for_pager(entered, returned.is_set)
                    ui.loop.call_soon_threadsafe(resize)
                    assert resized.wait(5)
                finally:
                    pipe.send_text("q")

            ui.after_render += lambda _: entered.set() if shows_pager(ui) else None
            context = app._command_toolbar_context() if display == "command toolbar" else contextlib.nullcontext()
            with ThreadPoolExecutor() as executor:
                interaction = executor.submit(interact)
                with context:
                    try:
                        app.ppaged("\n".join(f"row {i:03d}" for i in range(100)))
                    finally:
                        returned.set()
                    interaction.result(timeout=5)

    written = stream.getvalue()
    begin, resize_at = written.index("\x1b[?1049h"), len(before_resize[0])
    return written[begin:resize_at], written[resize_at : written.rindex("\x1b[?1049l")], terminal


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_builtin_pager_never_erases_its_screen_from_the_corner(monkeypatch, display) -> None:
    """iTerm2 keeps a screen which is erased from its top-left corner, and so each page so erased.

    A renderer erases its screen that way when it is reset, which it is when the pager closes
    and each time the terminal is resized. A display started for the pager is reset as it stops.
    """
    before, after, terminal = written_by_resized_pager(monkeypatch, display)
    paged = before + after
    # Once for the pager's first frame, once for the resize, once for the frame after it, once to close.
    assert paged.count("\x1b[J") >= 4
    assert paged.count("\x1b[J") == paged.count(command_toolbar.ERASE_DOWN_FROM_FIRST_COLUMN)
    # The screen is not left until the pager closes, or the display started for it stops.
    assert paged.count("\x1b[?1049h") == 1
    assert "\x1b[?1049l" not in paged
    # The terminal's own way of erasing is back once the pager has closed.
    assert "erase_down" not in vars(terminal)


@pytest.mark.parametrize("display", ["command toolbar", "pager"])
def test_builtin_pager_scrolls_nothing_off_a_terminal_which_became_shorter(monkeypatch, display) -> None:
    """iTerm2 keeps what scrolls off the top of the alternate screen, and so the top of a page drawn as it shrinks.

    The size is read before a frame is drawn, so while a window is dragged smaller a frame can have more
    rows than the terminal has by then.
    """
    import pyte

    before, after, terminal = written_by_resized_pager(monkeypatch, display)
    screen = pyte.HistoryScreen(80, 15)
    pyte.Stream(screen).feed(before + after)
    assert list(screen.history.top) == []
    # The terminal's own way of writing is back once the pager has closed.
    assert "write" not in vars(terminal)


def test_builtin_pager_begins_at_the_top_of_a_terminal_which_put_rows_there(monkeypatch) -> None:
    """xterm brings rows back from its scrollback when it becomes taller, which moves the page and the cursor down."""
    import pyte

    before, after, _ = written_by_resized_pager(monkeypatch)
    # What the pager writes as it closes erases the page.
    page = after[: after.rindex(command_toolbar.ERASE_DOWN_FROM_FIRST_COLUMN)]
    screen = pyte.Screen(80, 27)
    stream = pyte.Stream(screen)
    stream.feed(before)
    top, column = screen.cursor.y, screen.cursor.x
    stream.feed(f"\x1b[H\x1b[3L\x1b[{top + 4};{column + 1}H{page}")
    assert [row.rstrip() for row in screen.display[:22]] == [f"row {number:03d}" for number in range(22)]
    assert "STATUS" in screen.display[23]
    assert [row.strip() for row in screen.display[24:]] == [""] * 3


def test_lent_terminal_is_erased_and_written_to_where_the_cursor_is() -> None:
    """What a suspended pager's renderer does goes to the shell's screen, whose rows above the cursor are not the pager's."""
    import pyte

    stream = Terminal()
    output = Vt100_Output(stream, lambda: Size(rows=5, columns=20), enable_cpr=False)
    renderer = Renderer(Style([]), output, full_screen=True)
    with (
        command_toolbar.erasing_from_the_second_column(renderer),
        command_toolbar.moving_down_without_line_breaks(renderer),
    ):
        output.write("\r\n")
        # As a renderer does when the terminal is resized.
        renderer.erase(leave_alternate_screen=False)
    screen = pyte.Screen(20, 5)
    pyte.Stream(screen).feed("one\r\ntwo\r\nthree\r\nfour\r\nfive" + stream.getvalue())
    assert [row.rstrip() for row in screen.display] == ["two", "three", "four", "five", ""]


@pytest.mark.parametrize("row", [0, 1, 11, 23])
def test_erase_down_from_first_column_erases_what_erase_down_does(row) -> None:
    """The longer way round leaves the same screen, and the cursor where it was."""
    import pyte

    def shown(erase: str) -> tuple[list[str], int, int]:
        screen = pyte.Screen(20, 24)
        stream = pyte.Stream(screen)
        stream.feed("\r\n".join(f"row {number:02d} filled to the edge"[:20] for number in range(24)))
        stream.feed(f"\x1b[{row + 1};1H{erase}")
        return list(screen.display), screen.cursor.x, screen.cursor.y

    kept = [f"row {number:02d} filled to the edge"[:20] for number in range(row)]
    assert shown(command_toolbar.ERASE_DOWN_FROM_FIRST_COLUMN) == shown("\x1b[J")
    assert shown(command_toolbar.ERASE_DOWN_FROM_FIRST_COLUMN) == (kept + [" " * 20] * (24 - row), 0, row)


def test_builtin_pager_eof_restores_prompt(toolbar_app, capsys) -> None:
    app, pipe, output = toolbar_app
    layout = app.main_session.app.layout

    def close_input(ui):
        if ui.full_screen:
            pipe.close()

    app.main_session.app.after_render += close_input
    with app._command_toolbar_context():
        # Losing the terminal's input while the pager is open ends the display as an ordinary shutdown, as it
        # does while no pager is open. The pager had the text, so it counts as shown, and the command carries on.
        assert app._command_toolbar.page("line\n" * 100, chop=False)
        assert app._command_toolbar._error is None
        app.poutput("after eof")
    assert capsys.readouterr().err == ""
    assert "after eof\n" in output.getvalue()
    assert app.main_session.app.layout is layout
    assert not app.main_session.app.full_screen
    assert not app.main_session.app.renderer.full_screen
    assert app.stdout is output


def test_builtin_pager_eof_before_it_opens_leaves_the_text_unshown(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app

    def input_ended(_func):
        # The terminal's input ended before the UI thread answered, which ends the display without an error.
        raise EOFError

    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        monkeypatch.setattr(toolbar, "_call_in_ui", input_ended)
        # Nothing has shown the text, so it is left for ppaged() to show some other way.
        assert not toolbar.page("line\n" * 100, chop=False)


def test_builtin_pager_after_eof_leaves_the_text_unshown(toolbar_app, capsys) -> None:
    """The terminal's input can end while a command runs, which then pages its output with no display left to do it."""
    app, pipe, output = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        pipe.close()
        toolbar._thread.join(timeout=2)
        assert not toolbar._thread.is_alive()
        assert toolbar._error is None
        assert toolbar.page("line\n" * 100, chop=False) is False
        app.poutput("after eof")
    assert capsys.readouterr().err == ""
    assert "after eof\n" in output.getvalue()


def test_builtin_pager_does_not_capture_redirected_output(toolbar_app, monkeypatch, tmp_path) -> None:
    app, _, output = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    target = tmp_path / "help.txt"
    with mock.patch("cmd2.command_toolbar.Pager") as pager, app._command_toolbar_context():
        app.onecmd_plus_hooks(f'help > "{target}"')
        pager.assert_not_called()
    assert "Cmd2 Commands" in target.read_text(encoding="utf-8")
    assert "Cmd2 Commands" not in output.getvalue()


@pytest.fixture
def expire_startup(monkeypatch):
    """Expire only this display's readiness wait, after its real render has started.

    The five-second waits are failure watchdogs, not simulated startup delays. Keep
    blocked workers alive for ownership assertions and join them before fixture teardown.
    """
    displays = []
    releases = []

    def install(app, *, block=True):
        entered = threading.Event()
        release = threading.Event()
        releases.append(release)
        original_init = command_toolbar.CommandToolbar.__init__

        def toolbar():
            entered.set()
            if block:
                assert release.wait(5), "test never released the display"
            return "STATUS"

        def init(display, *args, **kwargs):
            original_init(display, *args, **kwargs)
            displays.append(display)

            def expired(timeout=None):
                assert entered.wait(5), "display never entered its render callback"
                assert timeout is not None, "startup must bound its readiness wait"
                return False

            monkeypatch.setattr(display._ready, "wait", expired)

        app.main_session.bottom_toolbar = toolbar
        monkeypatch.setattr(command_toolbar.CommandToolbar, "__init__", init)
        if block:
            monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)
        return release

    yield install
    for release in releases:
        release.set()
    for display in displays:
        if display._thread is not None:
            display._thread.join(5)
            assert not display._thread.is_alive()


def test_command_toolbar_startup_does_not_wait_forever(toolbar_app, monkeypatch, expire_startup, capsys) -> None:
    """A display that never reports itself started must not hold the command thread.

    The readiness signal comes from the display's own thread, so anything that stops it
    arriving -- a render that never completes, a frame skipped forever -- would otherwise
    block the command that is waiting to run.
    """
    app, _, _ = toolbar_app
    expire_startup(app, block=False)
    monkeypatch.setattr(command_toolbar.CommandToolbar, "_display_started", lambda *args: None)
    monkeypatch.setattr(command_toolbar.CommandToolbar, "_display_started_without_app", lambda *args: None)

    ran = []
    with app._command_toolbar_context():
        ran.append(True)

    assert ran == [True]
    assert "did not start" in capsys.readouterr().err


def test_command_toolbar_startup_timeout_does_not_block_on_cleanup(toolbar_app, expire_startup, capsys) -> None:
    """A blocked render callback must not hold the command thread through teardown either.

    The readiness wait being bounded is only half of it: the display thread is still inside
    the callback, so the join that follows has to be bounded too. This blocks the callback for
    real rather than suppressing the readiness signal, which is what the earlier test did and
    why it could not see this.
    """
    app, _, _ = toolbar_app
    blocked = expire_startup(app)

    ran = []
    try:
        started = time.monotonic()
        with app._command_toolbar_context():
            ran.append(True)
        elapsed = time.monotonic() - started

        assert ran == [True]
        # Both bounded waits, and nothing unbounded between them.
        assert elapsed < 5
        assert "did not start" in capsys.readouterr().err
    finally:
        blocked.set()


def _block_the_display(app, blocked: threading.Event) -> None:
    """Wedge the running display inside a render callback it cannot leave.

    Waits until the callback has actually been entered. Asking for a redraw only *schedules*
    one, so returning before it runs leaves a race: the pause that follows may reach the
    display's event loop first, in which case it exits cleanly and there is no wedged thread
    to test against.
    """
    entered = threading.Event()

    def blocking_toolbar() -> str:
        entered.set()
        blocked.wait(timeout=10)
        return "STATUS"

    app.main_session.bottom_toolbar = blocking_toolbar
    app._command_toolbar.app.invalidate()
    assert entered.wait(timeout=5), "the display never reached the blocking callback"


def test_command_toolbar_suspension_does_not_hand_over_a_terminal_it_still_owns(toolbar_app, monkeypatch) -> None:
    """A pause that timed out did not stop anything, and must not pretend otherwise."""
    app, _, _ = toolbar_app
    blocked = threading.Event()
    monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)
    entered = []

    try:
        # The command context's own teardown fails the same way, for the same reason: the
        # display never stopped. That is the established contract for a stop that fails.
        with contextlib.suppress(RuntimeError), app._command_toolbar_context():
            display = app._command_toolbar
            assert display is not None
            _block_the_display(app, blocked)

            with pytest.raises(RuntimeError, match="did not stop"), app.suspend_bottom_toolbar():
                entered.append(True)

            # The guest never ran: the display still owns the application and the terminal.
            assert entered == []
            assert display.app.is_running is True
    finally:
        blocked.set()


@pytest.mark.parametrize("returns", [True, False], ids=["returns late", "does not return"])
def test_a_display_which_comes_back_too_late_does_not_share_the_terminal(toolbar_app, monkeypatch, capsys, returns) -> None:
    """Its thread would go on, and read the keys meant for the next program which is given the terminal."""
    app, _, _ = toolbar_app
    entered, blocked = threading.Event(), threading.Event()
    given = []

    def blocking_toolbar() -> str:
        entered.set()
        assert blocked.wait(5), "test never released the display"
        return "STATUS"

    def expired(timeout=None) -> bool:
        assert entered.wait(5), "the display never reached the blocking callback"
        if returns:
            blocked.set()
        return False

    try:
        with app._command_toolbar_context():
            display = app._command_toolbar
            with app.suspend_bottom_toolbar():
                # Not before the display has stopped, which it does in its own time
                if not returns:
                    monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)
                app.main_session.bottom_toolbar = blocking_toolbar
                monkeypatch.setattr(display._ready, "wait", expired)
            assert "did not start within" in capsys.readouterr().err
            if not returns:
                thread = display._thread
                with pytest.raises(RuntimeError, match="has not released"), app.suspend_bottom_toolbar():
                    given.append(True)
                blocked.set()
                thread.join(5)
            with app.suspend_bottom_toolbar():
                given.append(display.thread_is_alive)
        assert given == [False]
    finally:
        blocked.set()


def test_finalization_hooks_run_though_the_display_does_not_stop(toolbar_app, monkeypatch, capsys) -> None:
    """Such as one which closes a file or a connection. They need no terminal, and later commands have theirs as well."""
    app, _, _ = toolbar_app
    blocked = threading.Event()
    monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)
    restored = mock.Mock()
    monkeypatch.setattr(app, "_restore_terminal_settings", restored)
    finalized = []

    def hook(data: cmd2.plugin.CommandFinalizationData) -> cmd2.plugin.CommandFinalizationData:
        finalized.append(data.statement.command)
        return data

    app.register_cmdfinalization_hook(hook)
    try:
        with app._command_toolbar_context():
            _block_the_display(app, blocked)
            assert app.onecmd_plus_hooks("set") is False
            assert "did not stop" in capsys.readouterr().err
            assert app.onecmd_plus_hooks("quit") is True
            assert capsys.readouterr().err == ""
        assert finalized == ["set", "quit"]
        # The display still reads keys from the terminal
        restored.assert_not_called()
    finally:
        blocked.set()


@pytest.mark.parametrize("suspends", [False, True], ids=["once the command is over", "during the command"])
def test_a_display_which_does_not_stop_is_waited_for_and_reported_once(toolbar_app, monkeypatch, capsys, suspends) -> None:
    """Whatever wants the terminal first waits as long as it may, and nothing after it waits as long again."""
    app, _, _ = toolbar_app
    blocked = threading.Event()
    monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)
    waits = []

    def do_work(_) -> None:
        _block_the_display(app, blocked)
        thread = app._command_toolbar._thread
        join = thread.join

        def record(timeout=None) -> None:
            waits.append(timeout)
            join(timeout)

        monkeypatch.setattr(thread, "join", record)
        if suspends:
            # The command goes on without what it wanted the terminal for, and tells nobody
            with contextlib.suppress(RuntimeError), app.suspend_bottom_toolbar():
                pass

    monkeypatch.setattr(app, "do_work", do_work, raising=False)
    try:
        with app._command_toolbar_context():
            app.onecmd_plus_hooks("work")
        assert sum(waits) == command_toolbar._SHUTDOWN_TIMEOUT
        assert capsys.readouterr().err.count("Disabling the bottom toolbar during commands") == 1
    finally:
        blocked.set()


def test_a_finalization_hook_which_finds_the_display_does_not_stop_runs_once(toolbar_app, monkeypatch, capsys) -> None:
    """An error of its own is reported as any other of a hook's is."""
    app, _, _ = toolbar_app
    finalized = []

    def hook(data: cmd2.plugin.CommandFinalizationData) -> cmd2.plugin.CommandFinalizationData:
        finalized.append(data.statement.command)
        raise command_toolbar._DisplayStillRunningError("the hook's own")

    app.register_cmdfinalization_hook(hook)
    with app._command_toolbar_context():
        app.onecmd_plus_hooks("set")
    assert finalized == ["set"]
    assert "the hook's own" in capsys.readouterr().err


def test_command_toolbar_that_would_not_stop_is_not_used_again(toolbar_app, monkeypatch) -> None:
    """The surviving thread outlives this display object, so the refusal has to as well."""
    app, _, _ = toolbar_app
    blocked = threading.Event()
    monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)

    try:
        with contextlib.suppress(RuntimeError), app._command_toolbar_context():
            _block_the_display(app, blocked)
            with contextlib.suppress(RuntimeError), app.suspend_bottom_toolbar():
                pass

        assert app._command_toolbar_disabled is True

        # A later command must not start a second display over the one still running.
        with app._command_toolbar_context():
            assert app._command_toolbar is None
    finally:
        blocked.set()


def test_command_toolbar_that_would_not_stop_keeps_the_application(toolbar_app, monkeypatch) -> None:
    """Its layout and bindings are still in use; restoring them would pull them out from under it."""
    app, _, _ = toolbar_app
    blocked = threading.Event()
    monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)

    try:
        with contextlib.suppress(RuntimeError), app._command_toolbar_context():
            display = app._command_toolbar
            assert display is not None
            layout = display.app.layout
            _block_the_display(app, blocked)

            with contextlib.suppress(RuntimeError), app.suspend_bottom_toolbar():
                pass

            assert display.app.layout is layout
    finally:
        blocked.set()


def test_a_surviving_display_blocks_later_handoffs(toolbar_app, expire_startup) -> None:
    """Disabling future displays is not enough: the old one still owns the terminal."""
    app, _, _ = toolbar_app
    blocked = expire_startup(app)
    entered = []

    try:
        with app._command_toolbar_context():
            pass

        # The command display is gone as an object, but its thread is not.
        assert app._command_toolbar is None
        with pytest.raises(RuntimeError, match="terminal"), app.suspend_bottom_toolbar():
            entered.append(True)
        assert entered == []
    finally:
        blocked.set()


def test_a_surviving_display_blocks_the_prompt(toolbar_app, expire_startup) -> None:
    """Two readers on one terminal is not a state to keep prompting in."""
    app, _, _ = toolbar_app
    blocked = expire_startup(app)

    try:
        with app._command_toolbar_context():
            pass

        with pytest.raises(RuntimeError, match="terminal"):
            app._read_raw_input("> ", app.main_session)
    finally:
        blocked.set()


def test_the_refusal_lifts_when_the_display_finally_exits(toolbar_app, expire_startup) -> None:
    """The thread may yet finish, and the session should not stay broken if it does.

    Lifting the refusal is not the whole of it. The pause that timed out never restored the
    application it had borrowed, so the prompt that comes next would render with the command
    display's layout and key bindings unless that teardown is finished first.
    """
    app, _, _ = toolbar_app
    blocked = expire_startup(app)

    prompt_layout = app.main_session.app.layout
    prompt_bindings = app.main_session.app.key_bindings
    prompt_erase = app.main_session.app.erase_when_done

    with app._command_toolbar_context():
        pass
    surviving = app._display_holding_terminal
    assert surviving is not None
    assert app.main_session.app.layout is not prompt_layout

    blocked.set()
    surviving._thread.join(timeout=5)

    with app.suspend_bottom_toolbar():
        pass

    assert app._display_holding_terminal is None
    assert app.main_session.app.layout is prompt_layout
    assert app.main_session.app.key_bindings is prompt_bindings
    assert app.main_session.app.erase_when_done == prompt_erase


def test_cmdloop_waits_for_a_display_that_would_not_stop(toolbar_app, monkeypatch, capsys) -> None:
    """A toolbar callback that will not return must not end the session.

    The loop reports the display it gave up on, then waits for the terminal back before
    prompting on it again rather than failing out of cmdloop().
    """
    app, _, _ = toolbar_app
    blocked = threading.Event()
    monkeypatch.setattr(command_toolbar, "_SHUTDOWN_TIMEOUT", 0.01)
    lines = iter(["wedge", "quit"])
    holders = []

    def read_command_line(_prompt):
        holders.append(app._display_holding_terminal)
        return next(lines)

    def release_once_abandoned():
        deadline = time.monotonic() + 5
        while app._display_holding_terminal is None and time.monotonic() < deadline:
            time.sleep(0.01)
        blocked.set()

    def command(line, **kwargs):
        if line == "wedge":
            _block_the_display(app, blocked)
            threading.Thread(target=release_once_abandoned, daemon=True).start()
        return line == "quit"

    monkeypatch.setattr(app, "_read_command_line", read_command_line)
    monkeypatch.setattr(app, "onecmd_plus_hooks", command)
    try:
        app._cmdloop()
    finally:
        blocked.set()

    assert holders == [None, None]
    assert app.main_session.app.layout is app.main_session.layout
    err = capsys.readouterr().err
    assert "did not stop" in err
    assert "Waiting for the bottom toolbar" in err


def test_cmdloop_gives_up_on_a_stuck_display_at_ctrl_c(toolbar_app, monkeypatch) -> None:
    """A callback that never returns leaves Ctrl-C as the way out, which ends the loop cleanly."""
    app, _, _ = toolbar_app

    class Interrupted:
        @property
        def thread_is_alive(self) -> bool:
            raise KeyboardInterrupt

    app._display_holding_terminal = Interrupted()
    read = mock.Mock()
    monkeypatch.setattr(app, "_read_command_line", read)

    app._cmdloop()
    read.assert_not_called()


def test_ctrl_c_while_announcing_the_wait_ends_the_loop(toolbar_app, monkeypatch) -> None:
    """The terminal is cooked before the notice, so Ctrl-C may land while it is still printing."""
    app, _, _ = toolbar_app

    class Stuck:
        thread_is_alive = True

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    app._display_holding_terminal = Stuck()
    monkeypatch.setattr(app, "perror", interrupted)
    read = mock.Mock()
    monkeypatch.setattr(app, "_read_command_line", read)

    app._cmdloop()
    read.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pseudo-terminal")
def test_ctrl_c_reaches_the_wait_for_a_stuck_display(tmp_path) -> None:
    """A real Ctrl-C, not a simulated KeyboardInterrupt, has to end the wait.

    The stuck display left the terminal in raw mode, where the driver does not turn Ctrl-C
    into SIGINT. Only the display's own key binding does that, and its event loop is the one
    blocked in the toolbar callback.
    """
    import codecs
    import os
    import pty
    import select

    application = tmp_path / "application.py"
    application.write_text(
        "import threading\n"
        "from cmd2 import Cmd, ToolbarMode, command_toolbar\n"
        "command_toolbar._SHUTDOWN_TIMEOUT = 0.2\n"
        "wedged = threading.Event()\n"
        "entered = threading.Event()\n"
        "def toolbar():\n"
        "    if wedged.is_set():\n"
        "        entered.set()\n"
        "        threading.Event().wait()\n"
        "    return 'STATUS'\n"
        "class App(Cmd):\n"
        "    def do_wedge(self, _):\n"
        "        wedged.set()\n"
        "        self._command_toolbar.app.invalidate()\n"
        "        assert entered.wait(5)\n"
        "app = App(bottom_toolbar_mode=ToolbarMode.LEGACY)\n"
        "app.prompt = 'TEST> '\n"
        "app.main_session.bottom_toolbar = toolbar\n"
        "app.cmdloop()\n"
        "print('LOOP_ENDED', flush=True)\n",
        encoding="utf-8",
    )
    master, slave = pty.openpty()
    bootstrap = (
        "import os, fcntl, sys, termios; os.setsid(); "
        "fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
        "os.execv(sys.executable, [sys.executable, sys.argv[1]])"
    )
    env = dict(os.environ, TERM="xterm-256color")
    process = subprocess.Popen(
        [sys.executable, "-c", bootstrap, str(application)], stdin=slave, stdout=slave, stderr=slave, env=env
    )
    os.close(slave)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    transcript = ""

    def wait_until(predicate):
        nonlocal transcript
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.05)[0]:
                try:
                    data = decoder.decode(os.read(master, 65536))
                except OSError:
                    data = ""
                transcript += data
                if "\x1b[6n" in data:
                    # Answer prompt-toolkit's cursor-position request as a terminal would.
                    os.write(master, b"\x1b[1;1R")
            if predicate():
                return
        pytest.fail(f"terminal condition timed out:\n{transcript}")

    try:
        wait_until(lambda: "TEST>" in transcript)
        os.write(master, b"wedge\r")
        wait_until(lambda: "Waiting for the bottom toolbar" in transcript)
        os.write(master, b"\x03")
        wait_until(lambda: "LOOP_ENDED" in transcript)
    finally:
        os.close(master)
        process.kill()
        process.wait(timeout=5)


def test_a_surviving_display_stops_another_from_starting(toolbar_app, expire_startup) -> None:
    app, _, _ = toolbar_app
    blocked = expire_startup(app)

    try:
        with app._command_toolbar_context():
            pass
        with app._command_toolbar_context():
            assert app._command_toolbar is None
    finally:
        blocked.set()


def test_installing_the_legacy_proxy_twice_keeps_the_first(toolbar_app) -> None:
    """Falling back to legacy routing on a display that already routes through a proxy must
    not replace a proxy whose worker is mid-write; the newcomer is closed instead."""
    app, _pipe, _output = toolbar_app
    with app._command_toolbar_context():
        display = app._command_toolbar
        assert display is not None
        proxy = display._proxy
        assert proxy is not None
        display._install_legacy_proxy()
        assert display._proxy is proxy
        assert all(stream.proxy is proxy for stream in display._streams)


def test_legacy_proxy_uses_the_display_session_output_without_an_ambient_session(toolbar_app) -> None:
    """The fallback can be scheduled onto the loop from a context that never entered the
    display's app session. The proxy must still resolve its output from that session -- not
    create a fresh one, which on a console-less platform raises -- so it is built with the
    session active regardless of the caller's context."""
    from prompt_toolkit.application.current import AppSession, _current_app_session

    app, _pipe, _output = toolbar_app
    with app._command_toolbar_context():
        display = app._command_toolbar
        assert display is not None
        session_output = display._app_session.output
        display._pause()  # drop the proxy so _install_legacy_proxy rebuilds it
        # Stand in a context with no display session, the way an off-loop callback would.
        token = _current_app_session.set(AppSession())
        try:
            display._install_legacy_proxy()
        finally:
            _current_app_session.reset(token)
        assert display._proxy is not None
        assert display._proxy._output is session_output


def test_restoring_the_legacy_display_on_a_stopped_display_changes_nothing(toolbar_app) -> None:
    """The fallback can be scheduled just before the display stops; by the time it runs
    there is no display to switch, and it must not install routing into a closed one."""
    app, _pipe, _output = toolbar_app
    with app._command_toolbar_context():
        display = app._command_toolbar
        assert display is not None
    layout = app.main_session.app.layout
    display._restore_legacy_display()
    assert display._proxy is None
    assert app.main_session.app.layout is layout


class TestWaitingToKnowOfAnUnfinishedLine:
    """A pager waits for the terminal to say where the cursor is, and is woken as soon as it has."""

    @staticmethod
    def waiting(toolbar) -> None:
        toolbar._line_may_be_unfinished = True
        toolbar._line_is_known.clear()

    def test_the_answer_ends_the_wait_at_once(self, toolbar_app) -> None:
        app, _, _ = toolbar_app
        with app._command_toolbar_context():
            toolbar = app._command_toolbar
            with mock.patch.object(toolbar, "_reserved_bridge", return_value=object()):
                self.waiting(toolbar)
                answer = threading.Timer(0.05, toolbar._line_is_known.set)
                answer.start()
                started = time.monotonic()
                toolbar._wait_to_know_of_an_unfinished_line()
                answer.join()
                assert time.monotonic() - started < command_toolbar._CURSOR_REPORT_TIMEOUT

    def test_a_terminal_which_does_not_answer_is_given_up_on(self, toolbar_app) -> None:
        app, _, _ = toolbar_app
        with app._command_toolbar_context():
            toolbar = app._command_toolbar
            with (
                mock.patch.object(toolbar, "_reserved_bridge", return_value=object()),
                mock.patch.object(command_toolbar, "_CURSOR_REPORT_TIMEOUT", 0.25),
                mock.patch.object(toolbar, "_check_running") as check_running,
            ):
                self.waiting(toolbar)
                started = time.monotonic()
                toolbar._wait_to_know_of_an_unfinished_line()
                assert time.monotonic() - started >= 0.25
                # Looked at now and then, and not every few milliseconds
                assert 1 <= check_running.call_count <= 4
            toolbar._line_is_known.set()

    def test_a_display_which_has_stopped_ends_the_wait(self, toolbar_app) -> None:
        app, _, _ = toolbar_app
        with app._command_toolbar_context():
            toolbar = app._command_toolbar
            with (
                mock.patch.object(toolbar, "_reserved_bridge", return_value=object()),
                mock.patch.object(toolbar, "_check_running", side_effect=EOFError),
            ):
                self.waiting(toolbar)
                with pytest.raises(EOFError):
                    toolbar._wait_to_know_of_an_unfinished_line()
            toolbar._line_is_known.set()

    def test_there_is_nothing_to_wait_for_without_reserved_rows(self, toolbar_app) -> None:
        app, _, _ = toolbar_app
        with app._command_toolbar_context():
            toolbar = app._command_toolbar
            with mock.patch.object(toolbar, "_reserved_bridge", return_value=None):
                self.waiting(toolbar)
                started = time.monotonic()
                toolbar._wait_to_know_of_an_unfinished_line()
                assert time.monotonic() - started < 0.1
            toolbar._line_is_known.set()
