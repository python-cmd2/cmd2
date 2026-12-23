"""Command toolbar lifecycle and terminal integration tests."""

import contextlib
import gc
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from types import SimpleNamespace
from unittest import mock

import pytest
from prompt_toolkit.application import create_app_session, get_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.typeahead import get_typeahead
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.renderer import Renderer
from prompt_toolkit.shortcuts import PromptSession
from prompt_toolkit.styles import Style
from rich.table import Table

import cmd2.cmd2
from cmd2 import Cmd, Color, ToolbarMode, command_toolbar
from cmd2 import rich_utils as ru
from cmd2 import string_utils as su

from .conftest import RecordingOutput, Terminal
from .test_cmd2 import RendersOnce
from .test_pager import send_keys
from .toolbar.support import ContendedLock


def test_command_toolbar_refresh_and_output(toolbar_app, monkeypatch) -> None:
    app, _, output = toolbar_app
    refreshed = threading.Event()
    state = ["BEFORE"]
    threads = []

    def toolbar():
        threads.append(threading.current_thread())
        return state[0]

    def after_render(ui):
        # Content evaluation precedes drawing. Wait for the completed frame, and
        # inspect its cells: BEFORE and AFTER share the R in column five, so a
        # correct incremental redraw may emit only AFTE rather than the whole word.
        screen = ui.renderer._last_screen
        if screen is not None:
            size = ui.output.get_size()
            band = "".join(screen.data_buffer[size.rows - 1][x].char for x in range(size.columns))
            if band.rstrip() == "AFTER":
                refreshed.set()

    app.main_session.bottom_toolbar = toolbar
    app.main_session.app.after_render += after_render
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
        app.onecmd_plus_hooks(f'custom > "{destination}"')
        app.poutput("terminal output")

    assert destination.read_text(encoding="utf-8") == "before\nduring\nafter\n"
    assert "before" not in output.getvalue()
    assert "during" not in output.getvalue()
    assert "after" not in output.getvalue()
    assert "terminal output" in output.getvalue()
    assert app.stdout is output


@pytest.mark.usefixtures("short_pipe_start_wait")
def test_command_toolbar_pipe_output(toolbar_app) -> None:
    app, _, output = toolbar_app
    with app._command_toolbar_context():
        app.onecmd_plus_hooks(f'help | "{sys.executable}" -S -c "import sys; print(sys.stdin.read().upper())"')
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
        pytest.param("one\ntwo", 2, 22, id="drawn by the main prompt"),
        pytest.param("one", None, 23, id="never drawn"),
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
            # The terminal has 24 rows.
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
        return SimpleNamespace(dwSize=SimpleNamespace(X=80, Y=24))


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

        # A TimeoutError raised by the callback is the same class the pending future
        # reports itself with, and must not be mistaken for one.
        with pytest.raises(TimeoutError, match="slow ui call"):
            toolbar._call_in_ui(lambda: fail(TimeoutError("slow ui call")))

        # A callback that outlives the poll interval keeps waiting instead of giving up.
        assert toolbar._call_in_ui(lambda: time.sleep(0.11) or "finished") == "finished"


def test_command_toolbar_ui_call_returns_a_result_that_lands_during_the_poll(toolbar_app, monkeypatch) -> None:
    """A callback finishing while the poll expires must return its value, not a timeout.

    `concurrent.futures.TimeoutError` is `TimeoutError` on Python 3.11+, so the poll
    expiring and the callback raising a timeout of its own are indistinguishable by type.
    Re-raising the caught exception once the future is done therefore reports a timeout for
    a call that actually succeeded.
    """
    app, _, _ = toolbar_app

    class RacyFuture(Future):
        """Completes, and only then reports the poll as having expired."""

        def __init__(self) -> None:
            super().__init__()
            self._polled = False

        def result(self, timeout=None):  # type: ignore[no-untyped-def]
            if timeout is not None and not self._polled:
                self._polled = True
                super().result(timeout=5)  # let the callback finish first
                raise FutureTimeoutError  # then act as though the poll had expired
            return super().result(timeout)

    monkeypatch.setattr(command_toolbar, "Future", RacyFuture)
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        assert toolbar._call_in_ui(lambda: "finished") == "finished"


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


def test_command_toolbar_ui_call_reports_display_failure(toolbar_app, capsys, monkeypatch) -> None:
    app, _, _ = toolbar_app
    with app._command_toolbar_context():
        toolbar = app._command_toolbar
        loop = toolbar.app.loop
        schedule = loop.call_soon_threadsafe
        failed = threading.Event()

        class FailedDisplayFuture(Future):
            def result(self, timeout=None):
                assert timeout is not None
                toolbar._thread.join(5)
                assert not toolbar._thread.is_alive()
                assert not self.done()
                raise FutureTimeoutError

        monkeypatch.setattr(command_toolbar, "Future", FailedDisplayFuture)

        def die(*args, **kwargs):
            # The display dies instead of running the queued callback, so the future
            # the command is waiting on never resolves. Only drop that one request,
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


def test_command_toolbar_is_not_retried_after_a_startup_failure(toolbar_app, capsys) -> None:
    app, _, _ = toolbar_app

    def broken_toolbar():
        raise ValueError("broken toolbar")

    app.main_session.bottom_toolbar = broken_toolbar
    with app._command_toolbar_context():
        pass
    assert "broken toolbar" in capsys.readouterr().err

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
    entered, refreshed, moved, found = (threading.Event() for _ in range(4))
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
            assert entered.wait(2)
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
            app.ppaged("\n".join(f"row {i:03d}" for i in range(100)))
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
        return SimpleNamespace(dwSize=SimpleNamespace(X=self.size.columns + 1, Y=self.size.rows))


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


def test_builtin_pager_needs_an_already_running_toolbar(toolbar_app, monkeypatch) -> None:
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    # Outside the command loop there is no toolbar to page inside. Starting one here
    # would wrap the terminal streams and enter raw mode where the docs promise not to.
    with (
        mock.patch.object(command_toolbar.CommandToolbar, "start") as start,
        mock.patch("subprocess.Popen") as external,
    ):
        app.ppaged("row\n" * 200)
    start.assert_not_called()
    external.assert_called_once()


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


def test_builtin_pager_output_survives_a_toolbar_which_fails_while_paging(toolbar_app, monkeypatch, capsys) -> None:
    """A toolbar callback which raises while output is paged stops the toolbar, and not the command.

    The built-in pager is drawn by the toolbar's display, so it closes with it. What it was showing
    is then paged the way it is where no toolbar is running.
    """
    app, _, _ = toolbar_app
    app.use_builtin_pager = True
    monkeypatch.setattr(app, "stdin", Terminal())
    monkeypatch.setenv("TERM", "xterm")
    prompt_layout = app.main_session.app.layout

    def toolbar_text():
        if app.main_session.app.full_screen:
            raise ValueError("broken toolbar")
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


def test_builtin_pager_output_survives_a_toolbar_which_fails_as_it_is_measured(toolbar_app, monkeypatch, capsys) -> None:
    """page() measures the toolbar to know how many rows are left for the text, which can call the toolbar's callback.

    A callback which raises then ends the display, as one which raises for a frame does. The command is not
    ended by it, and what it has to show goes on some other way.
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
                raise ValueError("broken toolbar")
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


def written_by_resized_pager(monkeypatch) -> tuple[str, str, Vt100_Output]:
    """Return what a pager 24 rows high writes to its own screen, before and after one resize, and the output it writes to."""
    stream = Terminal()
    before_resize: list[str] = []
    entered, resized = threading.Event(), threading.Event()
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
                    assert entered.wait(2)
                    ui.loop.call_soon_threadsafe(resize)
                    assert resized.wait(2)
                finally:
                    pipe.send_text("q")

            ui.after_render += lambda _: entered.set() if ui.full_screen else None
            with ThreadPoolExecutor() as executor:
                interaction = executor.submit(interact)
                with app._command_toolbar_context():
                    app.ppaged("\n".join(f"row {i:03d}" for i in range(100)))
                    interaction.result(timeout=2)

    written = stream.getvalue()
    begin, resize_at = written.index("\x1b[?1049h"), len(before_resize[0])
    return written[begin:resize_at], written[resize_at : written.rindex("\x1b[?1049l")], terminal


def test_builtin_pager_never_erases_its_screen_from_the_corner(monkeypatch) -> None:
    """iTerm2 keeps a screen which is erased from its top-left corner, and so each page so erased.

    A renderer erases its screen that way when it is reset, which it is when the pager closes
    and each time the terminal is resized.
    """
    before, after, terminal = written_by_resized_pager(monkeypatch)
    paged = before + after
    # Once for the pager's first frame, once for the resize, once for the frame after it, once to close.
    assert paged.count("\x1b[J") >= 4
    assert paged.count("\x1b[J") == paged.count(command_toolbar.ERASE_DOWN_FROM_FIRST_COLUMN)
    # The terminal's own way of erasing is back once the pager has closed.
    assert "erase_down" not in vars(terminal)


def test_builtin_pager_scrolls_nothing_off_a_terminal_which_became_shorter(monkeypatch) -> None:
    """iTerm2 keeps what scrolls off the top of the alternate screen, and so the top of a page drawn as it shrinks.

    The size is read before a frame is drawn, so while a window is dragged smaller a frame can have more
    rows than the terminal has by then.
    """
    import pyte

    before, after, terminal = written_by_resized_pager(monkeypatch)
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
