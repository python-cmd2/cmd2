"""Reservation boundaries interpreted by a terminal, rather than a fixed row-one CPR stub."""

import asyncio
import contextlib
import copy
import io
import re
import signal
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pyte
import pytest
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.data_structures import Size
from prompt_toolkit.shortcuts import PromptSession
from prompt_toolkit.shortcuts.choice_input import ChoiceInput
from prompt_toolkit.styles import DynamicStyle

from cmd2 import Cmd, command_toolbar, plugin
from cmd2 import string_utils as su
from cmd2.theme import get_pt_theme
from cmd2.toolbar.reserved_toolbar import ReservedToolbar
from cmd2.toolbar_mode import ToolbarMode
from cmd2.utils import StdSim

from .support import LAST_BLANK, ApplicationHarness


class TerminalScreen(pyte.HistoryScreen):
    """Keep DECRC's physical position even when it is outside the scroll margins.

    pyte 0.8.2 unconditionally clamps a restored cursor to the margins. iTerm2 and
    tmux retain the physical row when origin mode is off; that distinction is the
    bug these tests exercise. Let pyte restore against the whole screen in that mode.

    A test can also ask for the alternate screen to be a screen of its own, which pyte does
    not have: see ``models_alternate_screen``.
    """

    def restore_cursor(self) -> None:
        margins = self.margins
        if self.savepoints and not self.savepoints[-1].origin:
            self.margins = None
        try:
            super().restore_cursor()
        finally:
            self.margins = margins

    def cursor_up(self, count: int | None = None) -> None:
        """Move up, and forget to start another row for the next character if the cursor's row was full.

        pyte forgets it when the cursor is restored, as tmux does, but not here, where every terminal does.
        """
        super().cursor_up(count)
        self.cursor.x = min(self.cursor.x, self.columns - 1)

    #: Private mode 1049, which switches to the alternate screen and back. pyte ignores it,
    #: and draws what a full-screen application sends over the main screen.
    ALTERNATE_SCREEN = 1049

    #: Whether to switch screens as a terminal does. Off unless a test asks, so the others go
    #: on reading a pager's rows from the one screen pyte has.
    models_alternate_screen = False

    #: Where the cursor goes when the terminal is told to leave the alternate screen while it
    #: is on the main one. Terminals differ. "xterm" puts it where the main screen last saved
    #: it, by DECSC or by a switch. "tmux" puts it where it was at the last switch, however
    #: long ago that was, which is what tmux 3.8 was seen to do.
    cursor_after_a_leave_on_the_main_screen = "xterm"

    #: The main screen while the alternate one is shown: its cells and how much history it had
    _main_screen: tuple[Any, int] | None = None

    #: Where the cursor was when the main screen last saved it, and when it was last left
    _main_saved_cursor: Any = None
    _main_cursor_at_switch: Any = None

    @property
    def in_alternate_screen(self) -> bool:
        """Whether the alternate screen is the one shown."""
        return self._main_screen is not None

    def save_cursor(self) -> None:
        if not self.in_alternate_screen:
            self._main_saved_cursor = copy.copy(self.cursor)
        super().save_cursor()

    def set_mode(self, *modes: int, **kwargs: Any) -> None:
        if self.models_alternate_screen and kwargs.get("private") and self.ALTERNATE_SCREEN in modes:
            # The cursor is saved on the way out of the main screen, and the alternate one starts empty
            if not self.in_alternate_screen:
                self._main_saved_cursor = self._main_cursor_at_switch = copy.copy(self.cursor)
                self._main_screen = (self.buffer, len(self.history.top))
            self.buffer = type(self.buffer)(self.buffer.default_factory)
            self.dirty.update(range(self.lines))
        super().set_mode(*modes, **kwargs)

    def reset_mode(self, *modes: int, **kwargs: Any) -> None:
        if self.models_alternate_screen and kwargs.get("private") and self.ALTERNATE_SCREEN in modes:
            if self._main_screen is not None:
                # Nothing the alternate screen scrolled off is kept
                (self.buffer, history), self._main_screen = self._main_screen, None
                while len(self.history.top) > history:
                    self.history.top.pop()
                cursor = self._main_cursor_at_switch
            elif self.cursor_after_a_leave_on_the_main_screen == "tmux":
                cursor = self._main_cursor_at_switch or self.cursor
            else:
                cursor = self._main_saved_cursor
            if cursor is not None:
                self.cursor = copy.copy(cursor)
            else:
                self.cursor_position()
            self.dirty.update(range(self.lines))
        super().reset_mode(*modes, **kwargs)

    #: Whether a screen which grows shows rows of its scrollback again, above what it had, as VTE, tmux
    #: and iTerm2 do. xterm adds empty rows at the bottom.
    brings_rows_back = False

    def resize(self, lines: int | None = None, columns: int | None = None) -> None:
        """Shrink as a terminal does, which keeps the cursor on the text it is in.

        pyte clips from the top, inside the scroll margins, and leaves the cursor on the row it
        was on, which then holds something else or is off the screen. xterm, VTE and tmux clip
        the rows below the cursor, and the band's old rows go with those. If that is not enough
        everything moves up, the cursor with it, and what goes off the top is in the scrollback.
        """
        lines = lines or self.lines
        if lines < self.lines:
            above = max(0, self.cursor.y - (lines - 1))
            for _ in range(above):
                self.history.top.append(self.buffer.pop(0, self.buffer.default_factory()))
                for y in sorted(self.buffer):
                    self.buffer[y - 1] = self.buffer.pop(y)
            self.cursor.y -= above
            for y in range(lines, self.lines):
                self.buffer.pop(y, None)
            self.lines = lines
            self.dirty.update(range(lines))
            self.set_margins()
        added = lines - self.lines
        super().resize(lines=lines, columns=columns)
        for _ in range(min(added, len(self.history.top)) if self.brings_rows_back else 0):
            for y in sorted(self.buffer, reverse=True):
                self.buffer[y + 1] = self.buffer.pop(y)
            self.buffer[0] = self.history.top.pop()
            self.cursor.y += 1


class EmulatedTerminal(io.StringIO):
    """Parse output and answer CPR where the cursor actually is when the query arrives."""

    def __init__(self, rows, reply) -> None:
        super().__init__()
        self.screen = TerminalScreen(80, rows, history=1000)
        self.reports = []

        def respond(data):
            self.reports.append(self.screen.cursor.y + 1)
            reply(data)

        self.screen.write_process_input = respond
        self.parser = pyte.Stream(self.screen)
        self.buffer = SimpleNamespace(write=lambda data: self.write(data.decode("utf-8")))

    def write(self, data):
        count = super().write(data)
        # The tty's output processing supplies carriage returns to subprocess newlines.
        self.parser.feed(data.replace("\n", "\r\n"))
        return count

    def isatty(self) -> bool:
        return True


@pytest.fixture
def terminal_harness(request):
    rows = getattr(request, "param", 24)
    harness = ApplicationHarness(rows=rows)
    stream = EmulatedTerminal(rows, harness.pipe.send_text)
    harness.stream = stream
    harness.backend.stdout = stream
    harness.app.stdout = stream
    try:
        yield harness, stream
    finally:
        harness.close()


@contextlib.contextmanager
def answers_held_back(terminal, seconds: float | None = None) -> Iterator[None]:
    """Have the terminal say where its cursor was only as this ends, or so long after the first time it is asked."""
    answer = terminal.screen.write_process_input
    held: list[str] = []
    lock = threading.Lock()

    def let_go() -> None:
        with lock:
            terminal.screen.write_process_input = answer
            for data in held:
                answer(data)
            held.clear()

    def hold(data: str) -> None:
        with lock:
            if terminal.screen.write_process_input is answer:
                answer(data)
                return
            held.append(data)
            if seconds is not None and len(held) == 1:
                threading.Timer(seconds, let_go).start()

    terminal.screen.write_process_input = hold
    try:
        yield
    finally:
        let_go()


def read_prompt(harness, terminal, expected_toolbar="STATUS") -> None:
    """Use the real input reader and CPR binding, then accept a prompt with known height."""
    ui = harness.app.main_session.app
    sent = False

    def ready(app):
        nonlocal sent
        if not sent and app.renderer._min_available_height > 0:
            sent = True
            harness.pipe.send_text("next\n")

    ui.after_render += ready
    watchdog = threading.Timer(5, harness.pipe.close)
    watchdog.daemon = True
    watchdog.start()
    try:
        assert harness.app._read_raw_input("TEST> ", harness.app.main_session) == "next"
        assert sent
        assert terminal.reports
        assert all(row < terminal.screen.lines for row in terminal.reports)
        assert terminal.screen.display[-1].startswith(expected_toolbar)
    finally:
        watchdog.cancel()
        watchdog.join()
        ui.after_render -= ready


def test_background_output_survives_return_to_active_prompt(terminal_harness) -> None:
    harness, terminal = terminal_harness
    ui = harness.app.main_session.app
    started = False
    finished = False
    sent = False
    task = None

    async def output():
        nonlocal finished
        await run_in_terminal(lambda: terminal.write("BACKGROUND MESSAGE\n"))
        finished = True
        ui.invalidate()

    def ready(app):
        nonlocal started, sent, task
        if not started and app.renderer._min_available_height > 0:
            started = True
            task = app.create_background_task(output())
        elif finished and not sent and app.renderer._min_available_height > 0:
            sent = True
            harness.pipe.send_text("next\n")

    ui.after_render += ready
    watchdog = threading.Timer(5, harness.pipe.close)
    watchdog.start()
    try:
        with harness.app._reserved_toolbar_context():
            assert harness.app._read_raw_input("TEST> ", harness.app.main_session) == "next"
            assert task is not None
            assert task.done()
            task.result()
            assert sum("BACKGROUND MESSAGE" in row for row in terminal.screen.display) == 1
            assert any(row.startswith("TEST> next") for row in terminal.screen.display)
            assert terminal.screen.display[-1].startswith("STATUS")
    finally:
        watchdog.cancel()
        watchdog.join()
        ui.after_render -= ready


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("STATUS\nsecond line", "STATUS" + " " * 73 + "…"),
        ("\nSTATUS", " " * 79 + "…"),
        ("S" * 81, "S" * 79 + "…"),
        ("S" * 78 + "广x", "S" * 78 + " …"),
    ],
)
def test_clipped_toolbar_survives_commands_and_prompt_refresh(terminal_harness, content, expected) -> None:
    harness, terminal = terminal_harness
    harness.app.main_session.bottom_toolbar = content
    with harness.app._reserved_toolbar_context():
        assert terminal.screen.display[-1] == expected
        with harness.app._command_toolbar_context():
            harness.app.poutput("ordinary output")
        assert terminal.screen.display[-1] == expected
        read_prompt(harness, terminal, expected_toolbar=expected)
        # A shorter dynamic replacement must remove the old text and indicator.
        harness.app.main_session.bottom_toolbar = "OK"
        assert harness.app.reserved_toolbar.refresh()
        assert terminal.screen.display[-1] == "OK" + " " * 77 + LAST_BLANK
    assert terminal.screen.margins is None
    assert terminal.screen.display[-1].strip() == ""


@pytest.mark.parametrize("row", [1, 22, 23, 24])
@pytest.mark.parametrize("reserved", [1, 2])
def test_acquisition_keeps_existing_output_and_cursor_above_the_band(terminal_harness, row, reserved) -> None:
    harness, terminal = terminal_harness
    terminal.write(f"\x1b[{row};1Hexisting output")
    with ReservedToolbar(harness.app.main_session, lambda: "STATUS", reserved_rows=reserved):
        expected_row = min(row, 24 - reserved)
        assert terminal.screen.cursor.y + 1 == expected_row
        assert terminal.screen.cursor.x == len("existing output")
        assert terminal.screen.display[expected_row - 1].startswith("existing output")
        assert terminal.screen.display[24 - reserved].startswith("STATUS")
    assert terminal.screen.margins is None


@pytest.mark.parametrize("terminal_harness", [12, 24, 40], indirect=True)
def test_a_prompt_started_on_the_bottom_row_gets_a_usable_cursor_report(terminal_harness, capsys) -> None:
    harness, terminal = terminal_harness
    terminal.write(f"\x1b[{terminal.screen.lines};1H")
    with harness.app._reserved_toolbar_context():
        # Fail before trying input if startup has left the cursor in the band.
        assert terminal.screen.cursor.y < terminal.screen.lines - 1
        read_prompt(harness, terminal)
    assert "doesn't support cursor position requests" not in capsys.readouterr().err
    assert terminal.screen.margins is None


@pytest.mark.parametrize("terminal_harness", [12, 24, 40], indirect=True)
def test_shell_output_scrolling_to_the_bottom_returns_a_working_prompt(terminal_harness, capfd) -> None:
    harness, terminal = terminal_harness
    # Exercise a real shell subprocess and ProcReader, echoing its captured bytes to
    # the same terminal as the toolbar. This supplies a real pipe rather than fileno()
    # on the in-memory terminal.
    harness.app.stdout = StdSim(terminal, echo=True)
    with harness.app._reserved_toolbar_context():
        command = f"!\"{sys.executable}\" -S -c \"print('out\\n' * 80, end='')\""
        harness.app.onecmd_plus_hooks(command)
        assert harness.app.last_result == 0
        assert terminal.screen.cursor.y == terminal.screen.lines - 2
        assert terminal.screen.display[-3].rstrip() == "out"
        assert terminal.screen.display[-1].startswith("STATUS")
        # Every emitted line must remain in the viewport or scrollback exactly once.
        history = ["".join(line[x].data for x in sorted(line)) for line in terminal.screen.history.top]
        assert sum(line.rstrip() == "out" for line in history + terminal.screen.display) == 80
        read_prompt(harness, terminal)
    assert "doesn't support cursor position requests" not in capfd.readouterr().err
    assert terminal.screen.margins is None


def test_release_does_not_erase_rows_from_a_changed_viewport(terminal_harness) -> None:
    harness, terminal = terminal_harness
    with harness.app._reserved_toolbar_context():
        # The reserved row was cropped by a resize; the new bottom row is application
        # output. CUP to the old row would clamp there and erase somebody else's text.
        terminal.screen.resize(lines=12, columns=80)
        harness.size = type(harness.size)(rows=12, columns=80)
        terminal.write("\x1b[12;1Hkeep this output")
    assert terminal.screen.display[-1].startswith("keep this output")
    assert terminal.screen.margins is None


def test_release_still_resets_margins_when_geometry_cannot_be_measured(terminal_harness, monkeypatch) -> None:
    harness, terminal = terminal_harness
    with harness.app._reserved_toolbar_context():

        def unavailable():
            raise OSError("terminal size unavailable")

        monkeypatch.setattr(harness.backend, "get_size", unavailable)
    assert terminal.screen.margins is None


def wait_for(predicate, timeout: float = 5.0) -> bool:
    """Poll until the display thread has done something observable, or give up."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def committed_frames(harness) -> list[int]:
    """Count frames the bridge actually committed; upstream's event fires only for those."""
    count = [0]

    def bump(app) -> None:
        count[0] += 1

    harness.app.main_session.app.after_render += bump
    return count


def resize(harness, terminal, rows: int, columns: int) -> None:
    """Resize the emulated terminal the way a real one is resized: all at once, margins reset."""
    terminal.screen.resize(lines=rows, columns=columns)
    terminal.screen.set_margins()
    harness.size = Size(rows=rows, columns=columns)


def shown_after(harness, terminal, action, *, prompt: str = "TEST> ") -> list[str]:
    """Return the rows with something on them once ``action`` has been taken at the prompt."""
    ui = harness.app.main_session.app
    errors: list[BaseException] = []
    shown: list[str] = []
    acting = None

    def is_drawn() -> bool:
        owed = harness.app.reserved_toolbar.bridge.needs_resynchronization
        return not owed and terminal.screen.display[-1].startswith("STATUS")

    async def act() -> None:
        try:
            await action(ui)
            async with asyncio.timeout(5):
                while not is_drawn():  # noqa: ASYNC110 - watches the terminal, which has no event for it
                    await asyncio.sleep(0.001)
            shown.extend(row.rstrip() for row in terminal.screen.display if row.strip())
        except BaseException as error:  # noqa: BLE001 - reported outside prompt-toolkit's event loop
            errors.append(error)
        finally:
            harness.pipe.send_text("\n")

    def ready(app) -> None:
        nonlocal acting
        if acting is None and app.renderer._min_available_height > 0 and app.renderer._cursor_pos.y == prompt.count("\n"):
            acting = app.create_background_task(act())

    ui.after_render += ready
    try:
        with harness.app._reserved_toolbar_context():
            harness.app._read_raw_input(prompt, harness.app.main_session)
    finally:
        ui.after_render -= ready
    assert not errors, errors
    return shown


class TestPromptOfSeveralLines:
    """Its first line is above the one the cursor is on, which is all that a terminal can tell."""

    PROMPT = "one\ntwo\nthree> "
    PRINTED = ("line 0", "line 1", "line 2")

    def shown_after(self, harness, terminal, action) -> list[str]:
        """Return what is on the screen once ``action`` has been taken at the prompt."""
        terminal.write("\n".join(self.PRINTED) + "\n")
        return shown_after(harness, terminal, action, prompt=self.PROMPT)

    @pytest.mark.parametrize("rows", [20, 30])
    def test_a_resize_which_a_frame_notices_first_does_not_draw_it_twice(self, terminal_harness, rows) -> None:
        """The frame is drawn between the resize and its signal, which erases the prompt before it is drawn again."""
        harness, terminal = terminal_harness

        async def resize_and_draw(ui) -> None:
            bridge = harness.app.reserved_toolbar.bridge
            resize(harness, terminal, rows, 80)
            ui.renderer.render(ui, ui.layout)
            assert bridge.needs_resynchronization
            ui.invalidate()

        shown = self.shown_after(harness, terminal, resize_and_draw)
        assert shown == [*self.PRINTED, "one", "two", "three>", "STATUS"]

    @pytest.mark.parametrize("asks", [True, False], ids=["asked for", "read from the console"])
    def test_it_is_drawn_below_what_another_thread_had_a_program_print(self, terminal_harness, monkeypatch, asks) -> None:
        harness, terminal = terminal_harness
        printed = [f"guest {number}" for number in range(4)]
        if not asks:
            # As Windows does
            monkeypatch.setattr(
                harness.backend,
                "get_rows_below_cursor_position",
                lambda: terminal.screen.lines - terminal.screen.cursor.y,
            )

        def run_a_program() -> None:
            with harness.app.suspend_bottom_toolbar():
                terminal.write("\r\n" + "".join(f"{line}\r\n" for line in printed))

        async def have_it_run(ui) -> None:
            await asyncio.to_thread(run_a_program)
            ui.invalidate()

        shown = self.shown_after(harness, terminal, have_it_run)
        assert shown == [*self.PRINTED, "one", "two", "three>", *printed, "one", "two", "three>", "STATUS"]


@pytest.mark.skipif(not hasattr(signal, "SIGWINCH"), reason="this platform has no window-change signal")
class TestResizeSignal:
    """A resize during a command is passed to the display from the thread the signal comes to.

    A terminal sets its scroll region back to the whole screen when it is resized. Until the
    display has installed it again, command output runs on to the toolbar's row and is written
    over it. Left to prompt-toolkit's look at the size twice a second, that is most resizes.
    """

    def test_the_region_is_installed_again_without_waiting_for_the_size_poll(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        if threading.current_thread() is not threading.main_thread():  # pragma: no cover
            pytest.skip("signals are delivered to the main thread")
        # Nothing else which would have the display look at the size: no poll of it, and no
        # toolbar refresh to draw a frame. Only the signal can bring the news.
        ui = harness.app.main_session.app
        ui.terminal_size_polling_interval = None
        ui.refresh_interval = 0
        before = signal.getsignal(signal.SIGWINCH)
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            display = harness.app.reserved_toolbar.display
            assert display.geometry.physical_rows == 24
            # The frames a display draws as it starts would see the new size too. Wait them out.
            drawn = -1
            while drawn != ui.render_counter:
                drawn = ui.render_counter
                time.sleep(0.2)
            resize(harness, terminal, 30, 80)
            time.sleep(0.2)
            assert display.geometry.physical_rows == 24
            signal.raise_signal(signal.SIGWINCH)
            assert wait_for(lambda: display.geometry is not None and display.geometry.physical_rows == 30, timeout=2)
            assert wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))
            assert terminal.screen.margins == pyte.screens.Margins(0, 28)
        assert signal.getsignal(signal.SIGWINCH) is before

    def test_a_handler_which_was_already_there_still_hears_of_it(self, terminal_harness) -> None:
        harness, _ = terminal_harness
        if threading.current_thread() is not threading.main_thread():  # pragma: no cover
            pytest.skip("signals are delivered to the main thread")
        heard: list[int] = []

        def earlier(signum: int, _frame: Any) -> None:
            heard.append(signum)

        before = signal.signal(signal.SIGWINCH, earlier)
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                assert signal.getsignal(signal.SIGWINCH) is not earlier
                signal.raise_signal(signal.SIGWINCH)
                assert heard == [signal.SIGWINCH]
            assert signal.getsignal(signal.SIGWINCH) is earlier
        finally:
            signal.signal(signal.SIGWINCH, before)

    def test_a_handler_which_python_cannot_put_back_is_left_alone(self, terminal_harness, monkeypatch) -> None:
        """One installed from C is reported as None, which cannot be given to signal() again."""
        harness, _ = terminal_harness
        installed: list[Any] = []
        monkeypatch.setattr(signal, "getsignal", lambda _signum: None)
        monkeypatch.setattr(signal, "signal", lambda *args: installed.append(args))
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            pass
        assert not [args for args in installed if args[0] == signal.SIGWINCH]

    def test_a_display_started_off_the_main_thread_leaves_the_signal_alone(self, terminal_harness) -> None:
        """Only the main thread may install a handler, or be sent the signal."""
        harness, _ = terminal_harness
        before = signal.getsignal(signal.SIGWINCH)
        during: list[Any] = []

        def command() -> None:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                during.append(signal.getsignal(signal.SIGWINCH))

        thread = threading.Thread(target=command)
        thread.start()
        thread.join(timeout=10)
        assert during == [before]
        assert signal.getsignal(signal.SIGWINCH) is before

    def test_a_suspension_on_another_thread_leaves_no_handler_behind(self, terminal_harness) -> None:
        """That thread cannot put back what the main one installed, and the next command would add its own to it."""
        harness, _ = terminal_harness
        app = harness.app
        before = signal.getsignal(signal.SIGWINCH)
        installed: list[Any] = []

        def suspend() -> None:
            with app.suspend_bottom_toolbar():
                pass

        with app._reserved_toolbar_context():
            for _ in range(2):
                with app._command_toolbar_context():
                    for _ in range(2):
                        installed.append(signal.getsignal(signal.SIGWINCH))
                        thread = threading.Thread(target=suspend)
                        thread.start()
                        thread.join(timeout=5)
                        # The toolbar is displayed again, and still hears of a resize
                        assert signal.getsignal(signal.SIGWINCH) == installed[-1]
                        with app.suspend_bottom_toolbar():
                            assert signal.getsignal(signal.SIGWINCH) is before
                assert signal.getsignal(signal.SIGWINCH) is before
        assert before not in installed

    @pytest.mark.parametrize("last", ["the other thread", "the main thread", "neither"])
    def test_a_suspension_shared_with_another_thread_leaves_none_either(self, terminal_harness, last) -> None:
        """The last of the two to be done has the toolbar displayed again, unless the command ends before."""
        harness, _ = terminal_harness
        app = harness.app
        suspended, go_on = threading.Event(), threading.Event()
        heard: list[int] = []

        def suspend() -> None:
            with app.suspend_bottom_toolbar():
                suspended.set()
                go_on.wait(5)

        thread = threading.Thread(target=suspend)
        before = signal.signal(signal.SIGWINCH, lambda signum, _frame: heard.append(signum))
        try:
            earlier = signal.getsignal(signal.SIGWINCH)
            with app._reserved_toolbar_context():
                with app._command_toolbar_context():
                    thread.start()
                    assert suspended.wait(5)
                    if last != "neither":
                        with app.suspend_bottom_toolbar():
                            if last == "the main thread":
                                go_on.set()
                                thread.join(5)
                        go_on.set()
                        thread.join(5)
                        assert app._command_toolbar.is_active
                    signal.raise_signal(signal.SIGWINCH)
                    assert heard == [signal.SIGWINCH]
                assert signal.getsignal(signal.SIGWINCH) is earlier
        finally:
            go_on.set()
            thread.join(5)
            signal.signal(signal.SIGWINCH, before)


class TestResize:
    """A resize during a command reaches a display off the main thread through the size poll.

    The command display runs on its own thread, where no window-change signal can be
    attached, so the poll on ``output.get_size()`` is how a resize arrives there unless the
    main thread passes the signal on. These tests are of the poll.
    """

    @pytest.mark.parametrize("terminal_harness", [2, 3], indirect=True)
    @pytest.mark.parametrize("text", ["", "typed"])
    def test_minimum_height_reacquisition_through_idle_polling(self, terminal_harness, monkeypatch, text) -> None:
        """Fallback can erase a cached band before growth returns to exactly the same size."""
        harness, terminal = terminal_harness
        ui = harness.app.main_session.app
        ui.terminal_size_polling_interval = 0.01
        task = None
        polls = 0
        errors = []

        async def until(predicate):
            async with asyncio.timeout(5):
                while not predicate():  # noqa: ASYNC110 - observe upstream state without driving a redraw
                    await asyncio.sleep(0.01)

        async def transitions():
            try:
                if text:
                    harness.pipe.send_text(text)
                    await until(lambda: ui.current_buffer.text == text)
                for rows, columns in ((3, 80), (2, 80), (3, 80), (4, 40), (24, 100), (3, 80), (2, 80), (3, 80)):
                    baseline = polls
                    # Let upstream establish/settle its size baseline before changing it.
                    await until(lambda baseline=baseline: polls >= baseline + 2)
                    if harness.size != Size(rows=rows, columns=columns):
                        resize(harness, terminal, rows, columns)
                    toolbar = harness.app.reserved_toolbar
                    await until(lambda toolbar=toolbar, rows=rows: toolbar.is_active == (rows >= 3))
                    if rows >= 3:
                        await until(lambda toolbar=toolbar, rows=rows: toolbar.display.geometry.physical_rows == rows)
                        await until(lambda: terminal.screen.display[-1].startswith("STATUS"))
                    await until(lambda: any(row.startswith("TEST> " + text) for row in terminal.screen.display))
                    assert ui.current_buffer.text == text
                    assert ui.current_buffer.cursor_position == len(text)
            except Exception as error:  # noqa: BLE001 - report outside prompt-toolkit's event loop
                errors.append(error)
            finally:
                harness.pipe.send_text("\n")

        def ready(app):
            nonlocal task
            if task is None:
                task = ui.create_background_task(transitions())

        ui.after_render += ready
        try:
            with harness.app._reserved_toolbar_context():
                get_size = ui.output.get_size

                def observe_size():
                    nonlocal polls
                    try:
                        current = asyncio.current_task()
                    except RuntimeError:
                        current = None
                    if current is not None and current.get_coro().__name__ == "_poll_output_size":
                        polls += 1
                    return get_size()

                monkeypatch.setattr(ui.output, "get_size", observe_size)
                assert harness.app._read_raw_input("TEST> ", harness.app.main_session) == text
                assert task is not None
                task.result()
                if errors:
                    raise errors[0]
        finally:
            ui.after_render -= ready
        assert terminal.screen.margins is None

    @pytest.mark.parametrize("terminal_harness", [2], indirect=True)
    def test_initially_short_prompt_grows_and_accepts_visible_input(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        ui = harness.app.main_session.app
        resized = False
        sent = False

        def ready(app):
            nonlocal resized, sent
            if not resized:
                resized = True
                resize(harness, terminal, 24, 80)
                ui.loop.call_soon_threadsafe(ui._on_resize)
            elif not sent and harness.app.reserved_toolbar.is_active:
                sent = True
                harness.pipe.send_text("next\n")

        ui.after_render += ready
        watchdog = threading.Timer(5, harness.pipe.close)
        watchdog.start()
        try:
            with harness.app._reserved_toolbar_context():
                assert harness.app._read_raw_input("TEST> ", harness.app.main_session) == "next"
                assert any(row.startswith("TEST> next") for row in terminal.screen.display)
                assert terminal.screen.display[-1].startswith("STATUS")
        finally:
            watchdog.cancel()
            watchdog.join()
            ui.after_render -= ready

    @pytest.mark.parametrize("terminal_harness", [3], indirect=True)
    @pytest.mark.parametrize("partial", ["", "PARTIAL"])
    def test_quiet_command_reacquires_the_same_band(self, terminal_harness, monkeypatch, partial) -> None:
        """The command poll restores the whole band without disturbing unfinished output."""
        harness, terminal = terminal_harness
        harness.app.main_session.app.terminal_size_polling_interval = 0.01
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            toolbar = harness.app.reserved_toolbar
            output = harness.app._command_toolbar.app.output
            get_size = output.get_size
            polls = 0

            def observe_size():
                nonlocal polls
                try:
                    current = asyncio.current_task()
                except RuntimeError:
                    current = None
                if current is not None and current.get_coro().__name__ == "_poll_output_size":
                    polls += 1
                return get_size()

            monkeypatch.setattr(output, "get_size", observe_size)
            harness.app.stdout.write(partial)
            harness.app.stdout.flush()
            for rows in (2, 3, 4, 3, 2, 3):
                baseline = polls
                assert wait_for(lambda baseline=baseline: polls >= baseline + 2)
                resize(harness, terminal, rows, 80)
                assert wait_for(lambda rows=rows: toolbar.is_active == (rows >= 3))
                if rows >= 3:
                    assert wait_for(lambda rows=rows: toolbar.display.geometry.physical_rows == rows)
                    assert wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))
                if partial:
                    assert any(row.startswith(partial) for row in terminal.screen.display)
            harness.app.poutput(" COMPLETE")
            assert any(row.startswith(partial + " COMPLETE") for row in terminal.screen.display)
        assert terminal.screen.margins is None

    @pytest.mark.parametrize("terminal_harness", [2], indirect=True)
    def test_initially_short_terminal_acquires_during_a_quiet_command(self, terminal_harness, monkeypatch) -> None:
        harness, terminal = terminal_harness
        # Exercise the actual size poll, without explicitly invalidating or calling _on_resize.
        harness.app.main_session.app.terminal_size_polling_interval = 0.01
        with harness.app._reserved_toolbar_context():
            toolbar = harness.app.reserved_toolbar
            assert not toolbar.is_active
            output = harness.app.main_session.app.output
            get_size = output.get_size
            polled = threading.Event()

            def observe_size():
                size = get_size()
                try:
                    task = asyncio.current_task()
                except RuntimeError:
                    task = None
                # Identified by the name of prompt-toolkit's own polling coroutine,
                # Application._poll_output_size in the qualified 3.0.53. It is upstream
                # internal, so this is one of the places a version bump has to revisit.
                if task is not None and task.get_coro().__name__ == "_poll_output_size":
                    polled.set()
                return size

            monkeypatch.setattr(output, "get_size", observe_size)
            with harness.app._command_toolbar_context():
                # The upstream poll first establishes a baseline; resize after it has
                # sampled the short terminal, rather than racing its initial sample.
                assert polled.wait(5)
                resize(harness, terminal, 24, 80)
                assert wait_for(lambda: toolbar.is_active)
                assert output.get_size() == Size(rows=23, columns=80)
                assert wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))
                harness.app.stdout.write("PARTIAL")
                harness.app.stdout.flush()
        assert any(row.startswith("PARTIAL") for row in terminal.screen.display)
        assert terminal.screen.margins is None

    @pytest.mark.parametrize(("rows", "columns"), [(12, 40), (40, 100)])
    def test_a_resize_during_a_command_reinstalls_the_region_and_repaints(self, terminal_harness, rows, columns) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            ui = harness.app._command_toolbar.app
            resize(harness, terminal, rows, columns)
            # A resize during a command reaches the display through prompt-toolkit's size poll,
            # which reads the adapter -- now reporting the true physical height (see
            # test_the_virtual_size_follows_a_resize) -- and calls _on_resize. Drive that
            # handler once, deterministically, rather than racing the async poll's interval.
            ui.loop.call_soon_threadsafe(ui._on_resize)
            assert wait_for(lambda: terminal.screen.margins == pyte.screens.Margins(0, rows - 2))
            assert ui.output.get_size() == Size(rows=rows - 1, columns=columns)
            assert wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))
            assert harness.app.reserved_toolbar.display.geometry.physical_size == Size(rows=rows, columns=columns)
            # The band moved, so the old one must not linger as a second toolbar.
            assert sum(row.startswith("STATUS") for row in terminal.screen.display) == 1
            harness.app.poutput("after")
            assert terminal.screen.display[-1].startswith("STATUS")
        assert terminal.screen.margins is None

    def test_a_resize_keeps_the_row_which_a_command_has_gone_back_up_to(self, terminal_harness) -> None:
        """Only the rows below the cursor are cleared, and this one is not the empty row after a line of output."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            ui = harness.app._command_toolbar.app
            harness.app.stdout.write("block one\nblock two\n\x1b[2A")
            resize(harness, terminal, 30, 80)
            ui.loop.call_soon_threadsafe(ui._on_resize)
            assert wait_for(lambda: terminal.screen.margins == pyte.screens.Margins(0, 28))
            assert any(row.startswith("block one") for row in terminal.screen.display)

    def test_the_toolbar_follows_each_write_of_a_command(self, terminal_harness) -> None:
        """Without a refresh interval, output is all that has the toolbar drawn again."""
        harness, terminal = terminal_harness
        step = [0]
        harness.app.main_session.bottom_toolbar = lambda: f"STEP {step[0]}"
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            for number in range(1, 5):
                step[0] = number
                harness.app.poutput("done")
                assert wait_for(lambda number=number: terminal.screen.display[-1].startswith(f"STEP {number}"))

    def test_a_resize_at_the_prompt_reinstalls_the_region_and_keeps_the_prompt_usable(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        ui = harness.app.main_session.app
        resized = False

        def on_render(app) -> None:
            nonlocal resized
            if not resized:
                resized = True
                resize(harness, terminal, 12, 40)
                # At the prompt the signal handler is what fires; deliver what it would.
                ui.loop.call_soon_threadsafe(ui._on_resize)

        ui.after_render += on_render
        try:
            with harness.app._reserved_toolbar_context():
                read_prompt(harness, terminal)
                assert terminal.screen.margins == pyte.screens.Margins(0, 10)
                assert ui.output.get_size() == Size(rows=11, columns=40)
                assert terminal.screen.display[-1].startswith("STATUS")
                assert any(row.startswith("TEST> next") for row in terminal.screen.display)
        finally:
            ui.after_render -= on_render
        assert terminal.screen.margins is None


class TestDraggedWindow:
    """A window is resized many times a second while its edge is dragged.

    A terminal is told of the new size at once, but reads what is written to it in batches, some
    15 ms apart in VTE. So it has often been resized again by the time it reads what was written
    for the size before, and its rows are not where they were when that was written.
    """

    #: What is on the screen and in the scrollback before the prompt
    PRINTED = tuple(f"line {number:02d}" for number in range(40))

    @pytest.mark.parametrize("lines", [1, 3])
    @pytest.mark.parametrize(
        ("terminal_harness", "sizes"),
        [
            pytest.param(14, (16, 18, 20, 22), id="grows"),
            pytest.param(24, (22, 20, 18, 16), id="shrinks"),
            pytest.param(24, (22, 20, 18, 20, 22, 24), id="shrinks and grows"),
            pytest.param(14, (16, 18, 20, 18, 16, 14), id="grows and shrinks"),
            pytest.param(18, (20, 18, 20, 18, 20, 18), id="back and forth"),
        ],
        indirect=["terminal_harness"],
    )
    @pytest.mark.parametrize("brings_rows_back", [True, False])
    def test_dragging_the_window_at_the_prompt_keeps_the_output(
        self, terminal_harness, sizes, lines, brings_rows_back
    ) -> None:
        harness, terminal = terminal_harness
        harness.app._bottom_toolbar_reserved_lines = lines
        harness.app.main_session.bottom_toolbar = "\n".join(["STATUS"] * lines)
        terminal.screen.brings_rows_back = brings_rows_back
        ui = harness.app.main_session.app
        # On a slow computer it would ask for the cursor again, of a terminal which is not reading
        ui.terminal_size_polling_interval = None
        answer, read = terminal.screen.write_process_input, terminal.write
        unread: list[str] = []
        errors: list[BaseException] = []
        dragging = None

        def answer_and_read_no_more(data: str) -> None:
            terminal.write = lambda data: unread.append(data) or len(data)
            answer(data)

        def read_the_rest() -> None:
            terminal.screen.write_process_input, terminal.write = answer, read
            while unread:
                read(unread.pop(0))

        async def until(predicate) -> None:
            async with asyncio.timeout(5):
                while not predicate():  # noqa: ASYNC110 - watches the terminal, which has no event for it
                    await asyncio.sleep(0.001)

        async def drag() -> None:
            try:
                for rows in sizes:
                    # It is resized, and reads what was written for the size before
                    resize(harness, terminal, rows, 80)
                    read_the_rest()
                    # Told of the new size, cmd2 asks where the cursor is, and draws once it has the answer
                    terminal.screen.write_process_input = answer_and_read_no_more
                    ui._on_resize()
                    await until(lambda: any("STATUS" in data for data in unread))
                read_the_rest()
                ui._on_resize()
                await until(lambda: [row[:6] for row in terminal.screen.display[-lines:]] == ["STATUS"] * lines)
            except BaseException as error:  # noqa: BLE001 - reported outside prompt-toolkit's event loop
                errors.append(error)
            finally:
                read_the_rest()
                harness.pipe.send_text("\n")

        def ready(app) -> None:
            nonlocal dragging
            if dragging is None and app.renderer._min_available_height > 0:
                dragging = app.create_background_task(drag())

        terminal.write("\n".join(self.PRINTED) + "\n")
        ui.after_render += ready
        try:
            with harness.app._reserved_toolbar_context():
                assert harness.app._read_raw_input("TEST> ", harness.app.main_session) == ""
                assert not errors, errors
                history = ["".join(row[x].data for x in sorted(row)).rstrip() for row in terminal.screen.history.top]
                shown = [row.rstrip() for row in terminal.screen.display]
                assert [row for row in history + shown if row] == [*self.PRINTED, "TEST>", *["STATUS"] * lines]
        finally:
            ui.after_render -= ready

    @pytest.mark.parametrize("lines", [1, 3])
    @pytest.mark.parametrize("rows", [16, 32])
    @pytest.mark.parametrize("asked", [False, True], ids=["before the cursor is asked for", "before the answer"])
    def test_a_window_put_back_before_its_size_is_looked_at(self, terminal_harness, asked, rows, lines) -> None:
        """It has the size it had, but not its region, and the prompt can be on the toolbar's rows."""
        harness, terminal = terminal_harness
        terminal.screen.brings_rows_back = True
        harness.app._bottom_toolbar_reserved_lines = lines
        harness.app.main_session.bottom_toolbar = "\n".join(["STATUS"] * lines)
        ui = harness.app.main_session.app
        band = []
        read = terminal.write

        def resize_and_put_back() -> None:
            resize(harness, terminal, rows, 80)
            resize(harness, terminal, 24, 80)

        def put_back_before_the_answer(data: str) -> int:
            if "\x1b[6n" in data:
                terminal.write = read
                resize_and_put_back()
            return read(data)

        def drawn(app) -> None:
            if app.renderer._min_available_height == 0:
                return  # The terminal has yet to say where the cursor is
            if not band:
                if asked:
                    terminal.write = put_back_before_the_answer
                else:
                    resize_and_put_back()
                app.loop.call_soon(ui._on_resize)
                # The prompt is read whether or not it is drawn again
                app.loop.call_later(5, harness.pipe.send_text, "\n")
            elif len(band) == 1:
                harness.pipe.send_text("\n")
            band.append([row.rstrip() for row in terminal.screen.display[-lines - 2 :]])

        terminal.write("\n".join(self.PRINTED) + "\n")
        ui.after_render += drawn
        try:
            with harness.app._reserved_toolbar_context():
                assert harness.app._read_raw_input("TEST> ", harness.app.main_session) == ""
        finally:
            ui.after_render -= drawn
        assert len(band) > 1
        assert band[1] == [self.PRINTED[-1], "TEST>", *["STATUS"] * lines]


class TestSlowTerminal:
    def test_an_answer_which_output_has_overtaken_still_says_that_the_terminal_answers(
        self, terminal_harness, monkeypatch
    ) -> None:
        """As over a network, for a startup command which prints at once and takes longer than prompt-toolkit waits."""
        harness, terminal = terminal_harness
        app = harness.app
        ui = app.main_session.app
        time_is_up, noticed = threading.Event(), threading.Event()
        keys = ["next\n", "\x0c"]

        async def until_time_is_up(_seconds: float) -> None:
            while not time_is_up.is_set():  # noqa: ASYNC110 - set by another thread
                await asyncio.sleep(0.001)
            noticed.set()

        def ready(_ui) -> None:
            if keys and ui.renderer._min_available_height > 0:
                harness.pipe.send_text(keys.pop())

        monkeypatch.setattr("prompt_toolkit.renderer.sleep", until_time_is_up)
        with app._reserved_toolbar_context(), contextlib.ExitStack() as held_back:
            held_back.enter_context(answers_held_back(terminal))
            with app._command_toolbar_context():
                app.stdout.write("working\n")
                assert ui.renderer.waiting_for_cpr
                held_back.close()
                assert wait_for(lambda: not ui.renderer.waiting_for_cpr)
                time_is_up.set()
                assert noticed.wait(5)
            assert [row.rstrip() for row in terminal.screen.display[:2]] == ["working", ""]
            # Ctrl-L has the cursor asked for again, which needs a terminal that answers
            ui.after_render += ready
            try:
                assert app._read_raw_input("TEST> ", app.main_session) == "next"
            finally:
                ui.after_render -= ready
            assert not keys
            assert app.reserved_toolbar.is_active


class TestPartialLines:
    """Output that ends without a newline is a line in progress, not a line to redraw over."""

    @pytest.mark.parametrize("lines", [0, 22])
    def test_partial_output_survives_the_next_main_prompt(self, terminal_harness, lines) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context():
            with harness.app._command_toolbar_context():
                harness.app.stdout.write("out\n" * lines + "IMPORTANT PARTIAL")
                harness.app.stdout.flush()
            read_prompt(harness, terminal)
            history = ["".join(line[x].data for x in sorted(line)) for line in terminal.screen.history.top]
            visible = history + terminal.screen.display
            assert sum("IMPORTANT PARTIAL" in row for row in visible) == 1
            assert any("TEST> next" in row for row in visible)

    @pytest.mark.parametrize("written", ["KEPT", "KEPT\n", ""], ids=["unfinished", "finished", "nothing"])
    @pytest.mark.parametrize(
        "why", ["is disabled", "another thread", "does not start", "fails", "does not come back", "comes back and fails"]
    )
    def test_a_line_which_a_command_without_its_display_leaves_unfinished_is_above_the_next_prompt(
        self, terminal_harness, monkeypatch, why, written
    ) -> None:
        """What such a command writes goes straight to the terminal, where nothing here notices how it ends."""
        harness, terminal = terminal_harness
        app = harness.app
        no_more_threads = mock.Mock(side_effect=RuntimeError("can't start new thread"))
        with app._reserved_toolbar_context(), contextlib.ExitStack() as stack:
            if why == "is disabled":
                app._command_toolbar_disabled = True
            elif why == "another thread":
                monkeypatch.setattr(app, "_toolbar_suspensions", [-1])
                monkeypatch.setattr(app._pager_condition, "wait_for", lambda *_args, **_kwargs: False)
            with monkeypatch.context() as patched:
                if why == "does not start":
                    patched.setattr(threading.Thread, "start", no_more_threads)
                stack.enter_context(app._command_toolbar_context())
            display = app._command_toolbar
            assert (display is None) == (why in ("is disabled", "another thread", "does not start"))
            if why == "does not come back":
                with monkeypatch.context() as patched:
                    patched.setattr(threading.Thread, "start", no_more_threads)
                    with app.suspend_bottom_toolbar():
                        pass
            elif why == "comes back and fails":
                with app.suspend_bottom_toolbar():
                    pass
                assert wait_for(lambda: not app.reserved_toolbar.bridge.needs_resynchronization)
            if why in ("fails", "comes back and fails"):
                display.app.loop.call_soon_threadsafe(lambda: 1 / 0)
            assert display is None or wait_for(lambda: display.failed)
            app.stdout.write(written)
            stack.close()
            monkeypatch.undo()
            read_prompt(harness, terminal)
        rows = [row.rstrip() for row in terminal.screen.display]
        assert rows[: rows.index("TEST> next")] == written.splitlines()

    def test_a_prompt_after_a_command_with_its_display_does_not_wait_for_the_terminal(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context():
            bridge = harness.app.reserved_toolbar.bridge
            for _ in range(2):
                with harness.app._command_toolbar_context():
                    harness.app.stdout.write("KEPT")
                assert harness.app.reserved_toolbar.begin_prompt()
                assert not bridge.needs_resynchronization
            assert [row.rstrip() for row in terminal.screen.display[:3]] == ["KEPT", "KEPT", ""]

    @pytest.mark.parametrize("asks", ["read_input", "select"])
    def test_a_line_left_unfinished_without_a_display_is_above_a_question_of_the_command(self, terminal_harness, asks) -> None:
        harness, terminal = terminal_harness
        app = harness.app
        app._command_toolbar_disabled = True
        shown: list[str] = []

        def answer() -> None:
            wait_for(lambda: any("which" in row for row in terminal.screen.display))
            shown.extend(row.rstrip() for row in terminal.screen.display[:2])
            harness.pipe.send_text("\n" if asks == "read_input" else "\r")

        with app._reserved_toolbar_context(), app._command_toolbar_context(), ThreadPoolExecutor() as executor:
            app.stdout.write("KEPT")
            answered = executor.submit(answer)
            if asks == "read_input":
                app.read_input("which? ")
            else:
                app.select(["one", "two"], "which? ")
            answered.result()
        assert shown[0] == "KEPT"
        assert shown[1].strip().startswith("which?")

    @pytest.mark.parametrize("above", [0, 30], ids=["on the first row", "on the last row"])
    @pytest.mark.parametrize(
        ("texts", "kept"),
        [
            (["KEPT"], ["KEPT"]),
            (["KEPT\n"], ["KEPT"]),
            (["one\ntwo"], ["one", "two"]),
            (["W" * 80], ["W" * 80]),
            (["one", "two"], ["one", "two"]),
            ([""], []),
        ],
        ids=["unfinished", "finished", "two lines", "as wide as the terminal", "twice", "nothing"],
    )
    def test_a_line_which_a_thread_leaves_unfinished_at_the_prompt_is_kept(self, terminal_harness, above, texts, kept) -> None:
        """The prompt is erased for the output and drawn again below it."""
        harness, terminal = terminal_harness
        printed = [f"line {number}" for number in range(above)]
        terminal.write("".join(f"{line}\n" for line in printed))

        async def print_above(_ui) -> None:
            for text in texts:
                await run_in_terminal(lambda text=text: terminal.write(text))

        shown = shown_after(harness, terminal, print_above)
        expected = [*printed, *kept, "TEST>"]
        assert shown == [*expected[-23:], "STATUS"]

    def test_a_handoff_forgets_unfinished_output_so_the_prompt_is_not_pushed_down(self, terminal_harness) -> None:
        """A partial write followed by a guest that finishes the line: the guest moved the
        cursor to a fresh line, so the prompt must not add another one on the strength of a
        verdict about output the guest has since completed."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context():
            with harness.app._command_toolbar_context():
                harness.app.stdout.write("PARTIAL")
                harness.app.stdout.flush()
                with harness.app.suspend_bottom_toolbar():
                    harness.app.stdout.write("done\n")
                    harness.app.stdout.flush()
            read_prompt(harness, terminal)
            assert terminal.screen.display[0].startswith("PARTIALdone")
            assert terminal.screen.display[1].startswith("TEST> next")

    def test_guest_partial_output_survives_command_resume(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            with harness.app.suspend_bottom_toolbar():
                harness.app.stdout.write("PARTIAL")
                harness.app.stdout.flush()
            frames = committed_frames(harness)
            harness.app._command_toolbar.app.invalidate()
            assert wait_for(lambda: frames[0] > 0)
            assert wait_for(lambda: not harness.app.reserved_toolbar.bridge.needs_resynchronization)
            assert terminal.screen.cursor.x == 7
            harness.app.stdout.write("END\n")
            harness.app.stdout.flush()
            assert terminal.screen.display[0].startswith("PARTIALEND")

    @pytest.mark.parametrize(
        ("written", "shown"),
        [
            ("KEPT", ["KEPT", "TEST> next"]),
            ("W" * 80, ["W" * 80, "TEST> next"]),
            ("KEPT\n", ["KEPT", "TEST> next"]),
            ("", ["TEST> next", ""]),
        ],
        ids=["unfinished", "as wide as the terminal", "finished", "nothing"],
    )
    def test_a_line_which_another_program_leaves_unfinished_is_above_the_next_prompt(
        self, terminal_harness, written, shown
    ) -> None:
        """The prompt erases whole rows from the one the cursor is on, and what a program wrote bypasses the writer."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context():
            with harness.app._command_toolbar_context(), harness.app.suspend_bottom_toolbar():
                terminal.write(written)
            read_prompt(harness, terminal)
        assert [row.rstrip() for row in terminal.screen.display[:2]] == shown

    @pytest.mark.parametrize("late", [False, True], ids=["answers first", "answers late"])
    def test_output_which_follows_a_line_another_program_leaves_unfinished_continues_it(self, terminal_harness, late) -> None:
        """An answer which the output has overtaken says nothing of the line the output has finished since."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context():
            with harness.app._command_toolbar_context():
                bridge = harness.app.reserved_toolbar.bridge
                assert wait_for(lambda: not bridge._pending_cpr)
                with answers_held_back(terminal) if late else contextlib.nullcontext():
                    with harness.app.suspend_bottom_toolbar():
                        terminal.write("KEPT")
                    assert late or wait_for(lambda: not bridge._pending_cpr)
                    harness.app.stdout.write("MORE\n")
                    harness.app.stdout.flush()
            read_prompt(harness, terminal)
        assert [row.rstrip() for row in terminal.screen.display[:2]] == ["KEPTMORE", "TEST> next"]

    @pytest.mark.parametrize("late", [False, True], ids=["answers first", "answers late"])
    def test_a_line_which_another_program_leaves_unfinished_is_kept_by_the_pager(self, terminal_harness, late) -> None:
        harness, terminal = terminal_harness
        terminal.screen.models_alternate_screen = True
        with harness.app._reserved_toolbar_context():
            with harness.app._command_toolbar_context():
                bridge = harness.app.reserved_toolbar.bridge
                assert wait_for(lambda: not bridge._pending_cpr)
                with answers_held_back(terminal, 0.05) if late else contextlib.nullcontext():
                    with harness.app.suspend_bottom_toolbar():
                        terminal.write("KEPT")
                    assert late or wait_for(lambda: not bridge._pending_cpr)
                    assert run_pager(harness, terminal)
            read_prompt(harness, terminal)
        assert [row.rstrip() for row in terminal.screen.display[:2]] == ["KEPT", "TEST> next"]

    @pytest.mark.parametrize("written", ["", "\x1b[0m"], ids=["empty", "control sequence"])
    def test_output_which_shows_nothing_does_not_hide_a_line_left_unfinished(self, terminal_harness, written) -> None:
        """Every command ends with an empty write, which can overtake the terminal's answer."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context():
            with harness.app._command_toolbar_context():
                assert wait_for(lambda: not harness.app.reserved_toolbar.bridge._pending_cpr)
                with answers_held_back(terminal):
                    with harness.app.suspend_bottom_toolbar():
                        terminal.write("KEPT")
                    harness.app.stdout.write(written)
            read_prompt(harness, terminal)
        assert [row.rstrip() for row in terminal.screen.display[:2]] == ["KEPT", "TEST> next"]

    @pytest.mark.parametrize(("written", "unfinished"), [("KEPT", True), ("KEPT\n", False)])
    def test_a_windows_console_says_at_once_where_another_program_left_the_cursor(
        self, monkeypatch, terminal_harness, written, unfinished
    ) -> None:
        """It needs no request, and the application's output is not the console's while rows are reserved."""
        harness, terminal = terminal_harness

        def screen_buffer_info() -> SimpleNamespace:
            return SimpleNamespace(
                dwCursorPosition=SimpleNamespace(X=terminal.screen.cursor.x),
                srWindow=SimpleNamespace(Left=0, Top=0),
                dwSize=SimpleNamespace(X=80, Y=24),
            )

        monkeypatch.setattr(harness.backend, "get_win32_screen_buffer_info", screen_buffer_info, raising=False)
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            assert wait_for(lambda: not harness.app.reserved_toolbar.bridge._pending_cpr)
            with answers_held_back(terminal):
                with harness.app.suspend_bottom_toolbar():
                    terminal.write(written)
                assert harness.app.reserved_toolbar.bridge.has_unfinished_command_output is unfinished

    @pytest.mark.parametrize(
        ("command", "hook", "shown"),
        [
            ("output\n", "[took 0.1s] ", ["output", "[took 0.1s]", "TEST> next"]),
            ("output\n", "[took 0.1s]\n", ["output", "[took 0.1s]", "TEST> next"]),
            ("output", "", ["output", "TEST> next", ""]),
            ("output", " finished\n", ["output finished", "TEST> next", ""]),
            ("output", " unfinished", ["output unfinished", "TEST> next", ""]),
        ],
        ids=["unfinished", "finished", "nothing", "finishes the command's", "continues the command's"],
    )
    def test_a_line_which_a_finalization_hook_leaves_unfinished_is_above_the_next_prompt(
        self, terminal_harness, command, hook, shown
    ) -> None:
        """The display is stopped while the hooks run, and what they print goes straight to the terminal."""
        harness, terminal = terminal_harness
        app = harness.app

        def print_status(data: plugin.CommandFinalizationData) -> plugin.CommandFinalizationData:
            app.stdout.write(hook)
            return data

        app.register_cmdfinalization_hook(print_status)
        app.do_work = lambda _: app.stdout.write(command) and None
        with app._reserved_toolbar_context():
            with app._command_toolbar_context():
                app.onecmd_plus_hooks("work")
            read_prompt(harness, terminal)
        assert [row.rstrip() for row in terminal.screen.display[:3]] == shown

    @pytest.mark.parametrize("startup", [[], ["work"]], ids=["prompt first", "startup command"])
    @pytest.mark.parametrize("written", ["Loading...", "Loading...\n", ""], ids=["unfinished", "finished", "nothing"])
    def test_a_line_left_unfinished_before_the_command_loop_is_kept(self, terminal_harness, written, startup) -> None:
        """The shell or a preloop hook can leave one, before there is anything of cmd2's to notice."""
        harness, terminal = terminal_harness
        app = harness.app
        app.prompt = "TEST> "
        app.do_work = lambda _: app.stdout.write("output\n") and None
        app._startup_commands = list(startup)
        ui = app.main_session.app
        sent = False

        def ready(ui) -> None:
            nonlocal sent
            if not sent and ui.layout is app.main_session.layout and ui.renderer._min_available_height > 0:
                sent = True
                harness.pipe.send_text("quit\n")

        ui.after_render += ready
        watchdog = threading.Timer(5, harness.pipe.close)
        watchdog.start()
        try:
            terminal.write(written)
            with app._reserved_toolbar_context():
                app._cmdloop()
        finally:
            watchdog.cancel()
            watchdog.join()
        shown = f"{written}output\n" if startup else written
        if shown and not shown.endswith("\n"):
            shown += "\n"
        rows = [row.rstrip() for row in terminal.screen.display]
        assert rows[: rows.index("TEST> quit") + 1] == [*shown.splitlines(), "TEST> quit"]

    def _write_partial_and_redraw(self, harness, terminal, text: str) -> None:
        frames = committed_frames(harness)
        before = frames[0]
        harness.app.stdout.write(text)
        harness.app.stdout.flush()
        harness.app._command_toolbar.app.invalidate()
        assert wait_for(lambda: frames[0] > before)
        bridge = harness.app.reserved_toolbar.bridge
        assert wait_for(lambda: not bridge.needs_resynchronization and bridge.in_flight is None)

    def test_partial_output_survives_the_redraw_and_the_next_write_continues_it(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            self._write_partial_and_redraw(harness, terminal, "PARTIAL")
            assert terminal.screen.display[0].startswith("PARTIAL")
            assert (terminal.screen.cursor.x, terminal.screen.cursor.y) == (len("PARTIAL"), 0)
            harness.app.stdout.write("END\n")
            harness.app.stdout.flush()
            assert terminal.screen.display[0].startswith("PARTIALEND")
            assert terminal.screen.display[-1].startswith("STATUS")

    def test_partial_output_on_the_last_usable_row_survives_too(self, terminal_harness) -> None:
        """A whole-line delete there has nothing below it to delete, and takes the line itself."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            usable = terminal.screen.lines - 1
            harness.app.stdout.write("out\n" * (usable - 1))
            harness.app.stdout.flush()
            self._write_partial_and_redraw(harness, terminal, "PARTIAL")
            assert terminal.screen.cursor.y + 1 == usable
            assert terminal.screen.display[usable - 1].startswith("PARTIAL")
            harness.app.stdout.write("END\n")
            harness.app.stdout.flush()
            assert terminal.screen.display[usable - 2].startswith("PARTIALEND")
            assert terminal.screen.display[-1].startswith("STATUS")

    def test_partial_output_survives_a_resize(self, terminal_harness) -> None:
        """A resize during a command reflows the region but must not erase a line in progress;
        the next write continues it."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            ui = harness.app._command_toolbar.app
            harness.app.stdout.write("PARTIAL")
            harness.app.stdout.flush()
            resize(harness, terminal, 12, 80)
            # Installing margins precedes the toolbar repaint. Wait for the entire resize
            # callback before continuing output and inspecting the resulting screen.
            harness.app._command_toolbar._call_in_ui(ui._on_resize)
            assert terminal.screen.margins == pyte.screens.Margins(0, 10)
            harness.app.stdout.write("END\n")
            harness.app.stdout.flush()
            assert terminal.screen.display[0].startswith("PARTIALEND")
            assert terminal.screen.display[-1].startswith("STATUS")

    def test_partial_output_on_a_row_the_shrunk_band_takes_moves_up_with_its_cursor(self, terminal_harness) -> None:
        """Shrinking can leave the cursor's row inside the new band. The output there and the
        cursor move up into the usable region, column intact, before the band is painted."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            ui = harness.app._command_toolbar.app
            harness.app.stdout.write("out\n" * 11 + "PARTIAL")
            harness.app.stdout.flush()
            assert (terminal.screen.cursor.x, terminal.screen.cursor.y + 1) == (len("PARTIAL"), 12)
            resize(harness, terminal, 12, 80)
            harness.app._command_toolbar._call_in_ui(ui._on_resize)
            assert terminal.screen.margins == pyte.screens.Margins(0, 10)
            assert terminal.screen.display[-1].startswith("STATUS")
            # Row 12 is the band now; the line and its cursor were scrolled up to row 11.
            assert (terminal.screen.cursor.x, terminal.screen.cursor.y + 1) == (len("PARTIAL"), 11)
            assert terminal.screen.display[10].startswith("PARTIAL")
            harness.app.stdout.write("END\n")
            harness.app.stdout.flush()
            # The newline at the bottom of the usable region scrolls it, so the finished line
            # sits one row up; it must be complete, and nothing may have landed in the band.
            usable = terminal.screen.display[:-1]
            assert any(row.startswith("PARTIALEND") for row in usable)
            assert terminal.screen.display[-1].startswith("STATUS")
            assert "END" not in terminal.screen.display[-1]
            assert sum(row.startswith("STATUS") for row in terminal.screen.display) == 1

    def test_partial_output_survives_the_command_display_shutdown(self, terminal_harness) -> None:
        """Leaving the command context stops the empty display, whose shutdown must not erase
        the command output still on the line."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context():
            with harness.app._command_toolbar_context():
                harness.app.stdout.write("PARTIAL")
                harness.app.stdout.flush()
            assert terminal.screen.display[0].startswith("PARTIAL")
            assert terminal.screen.display[-1].startswith("STATUS")

    def test_a_carriage_return_progress_line_ends_on_its_final_value(self, terminal_harness) -> None:
        """A \r-updated progress line is a sequence of partial writes; each must survive its redraw."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            self._write_partial_and_redraw(harness, terminal, "Progress: 0%")
            assert terminal.screen.display[0].startswith("Progress: 0%")
            self._write_partial_and_redraw(harness, terminal, "\rProgress: 50%")
            assert terminal.screen.display[0].startswith("Progress: 50%")
            harness.app.stdout.write("\rProgress: 100%\n")
            harness.app.stdout.flush()
            assert terminal.screen.display[0].startswith("Progress: 100%")
            assert terminal.screen.display[-1].startswith("STATUS")


PAGER_BODY = "\n".join(f"row {index:03d}" for index in range(200))


def run_pager(harness, terminal, while_open=None) -> bool:
    """Page a body taller than the screen on the command display, then quit the pager.

    ``while_open`` runs on the driving thread once the pager has painted its first screen.
    The quit key is sent either way, so a pager that never draws fails the caller's
    assertion instead of hanging the blocking ``page()`` call forever.

    :return: whether the pager drew its first screen
    """
    display = harness.app._command_toolbar
    shown = threading.Event()
    created: list[Any] = []
    real_pager = command_toolbar.Pager

    def make_pager(*args: Any, **kwargs: Any) -> Any:
        pager = real_pager(*args, **kwargs)
        created.append(pager)
        return pager

    def drive() -> None:
        try:
            if wait_for(lambda: terminal.screen.display[0].startswith("row 000")):
                shown.set()
                if while_open is not None:
                    while_open()
        finally:
            try:
                harness.pipe.send_text("q")
            finally:
                # page() is left blocked forever by a pager which nothing closes: one that no
                # longer answers its quit key (its layout swapped out from under it, say), one
                # whose key could not be sent, or one created after this thread has gone. So
                # none of this can be skipped. The terminal is asked for as another reader would,
                # which closes a pager and lets no other open, and the test fails on an assertion
                # instead of hanging.
                try:
                    if created and not wait_for(created[0].closed.is_set, timeout=3):
                        raise AssertionError("the pager did not close on its quit key")
                finally:
                    if not created or not all(pager.closed.is_set() for pager in created):
                        display.pager_close_requested.set()

    with mock.patch.object(command_toolbar, "Pager", make_pager), ThreadPoolExecutor() as executor:
        future = executor.submit(drive)
        display.page(PAGER_BODY, chop=False)
        future.result(timeout=5)
    return shown.is_set()


class TestNestedPrompts:
    def test_abandoning_reservation_during_nested_input_restores_both_owners(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        session = PromptSession(input=harness.pipe, output=harness.backend, bottom_toolbar="STATUS")
        original_render = session.app.renderer.render
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            reserved = harness.app.reserved_toolbar

            def abandon():
                reserved.stop()
                harness.pipe.send_text("answer\n")

            assert harness.app._read_raw_input("Nested: ", session, pre_run=abandon) == "answer"
            assert reserved.bridge is None
            assert session.app.output is harness.backend
            assert session.app.renderer.render == original_render
            assert harness.app._command_toolbar._proxy is not None
            assert terminal.screen.margins is None

    def test_nested_resize_and_failed_guest_restore_the_main_owner(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        session = PromptSession(input=harness.pipe, output=harness.backend, bottom_toolbar="STATUS")
        original = session.app.renderer.render
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            main_bridge = harness.app.reserved_toolbar.bridge

            def fail():
                resize(harness, terminal, 12, 40)
                session.app._on_resize()
                raise ValueError("nested failure")

            with pytest.raises(ValueError, match="nested failure"):
                harness.app._read_raw_input("Nested: ", session, pre_run=fail)
            assert harness.app.reserved_toolbar.bridge is main_bridge
            assert session.app.renderer.render == original
            assert terminal.screen.margins == pyte.screens.Margins(0, 10)
            assert terminal.screen.display[-1].startswith("STATUS")
            read_prompt(harness, terminal)

    @pytest.mark.parametrize(
        ("kind", "keys", "expected"),
        [("input", "ans\t", "answer"), ("secret", "hidden-value\n", "hidden-value"), ("select", "\x1b[B\r", "two")],
    )
    def test_managed_input_keeps_the_band_and_one_reader(self, terminal_harness, kind, keys, expected) -> None:
        harness, terminal = terminal_harness
        created = []
        seen = []
        accepted = False
        selected = False

        def ready(app):
            nonlocal accepted, selected
            if not seen and app.renderer._min_available_height > 0:
                seen.append((terminal.screen.margins, terminal.screen.display[-1]))
                assert not harness.app._command_toolbar.thread_is_alive
                harness.pipe.send_text(keys + ("" if kind == "input" else "trailing\n"))
            elif kind == "input" and not selected and app.current_buffer.complete_state is not None:
                selected = True
                harness.pipe.send_text("\t")
            elif kind == "input" and not accepted and app.current_buffer.text.rstrip() == "answer":
                accepted = True
                harness.pipe.send_text("\rtrailing\n")

        def make_session(*args, **kwargs):
            session = PromptSession(*args, **kwargs)
            created.append(session)

            session.app.after_render += ready
            return session

        original_create = ChoiceInput._create_application

        def make_choice(choice):
            app = original_create(choice)
            app.after_render += ready
            return app

        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            before = len(terminal.getvalue())
            # The command's output reset the terminal
            terminal.screen.set_margins()
            watchdog = threading.Timer(5, harness.pipe.close)
            watchdog.start()
            try:
                with (
                    mock.patch("cmd2.cmd2.PromptSession", make_session),
                    mock.patch.object(ChoiceInput, "_create_application", make_choice),
                ):
                    if kind == "input":
                        result = harness.app.read_input("Value: ", choices=["answer"])
                    elif kind == "secret":
                        result = harness.app.read_secret("Secret: ")
                    else:
                        result = harness.app.select(["one", "two"])
                assert result.rstrip() == expected
                assert seen[0][0] == pyte.screens.Margins(0, 22)
                assert seen[0][1].startswith("STATUS")
                # They are given back with what is in them erased
                assert "\x1b[J\x1b[r" not in terminal.getvalue()[before:]
                assert harness.app._command_toolbar.thread_is_alive
                assert harness.app._read_raw_input("Next: ", harness.app.main_session) == "trailing"
                assert not harness.app.reserved_toolbar._nested_bridges
                if kind == "secret":
                    assert "hidden-value" not in terminal.getvalue()
            finally:
                watchdog.cancel()
                watchdog.join()

    @pytest.mark.parametrize("mode", ["reserved", "legacy"])
    def test_the_highlighted_choice_is_bold(self, terminal_harness, mode) -> None:
        harness, terminal = terminal_harness
        app = harness.app
        app._bottom_toolbar_mode = ToolbarMode(mode)
        # With the style which cmd2 gives the session it makes for itself
        app.main_session = PromptSession(
            input=harness.pipe, output=harness.backend, bottom_toolbar="STATUS", style=DynamicStyle(get_pt_theme)
        )
        bold: list[bool] = []

        def answer() -> None:
            wait_for(lambda: any("two" in row for row in terminal.screen.display))
            row = next(y for y, text in enumerate(terminal.screen.display) if "one" in text)
            bold.append(terminal.screen.buffer[row][terminal.screen.display[row].index("one")].bold)
            harness.pipe.send_text("\r")

        with app._reserved_toolbar_context(), app._command_toolbar_context(), ThreadPoolExecutor() as executor:
            answered = executor.submit(answer)
            assert app.select(["one", "two"]) == "one"
            answered.result()
        assert bold == [True]

    def test_the_toolbar_is_refreshed_while_a_selection_waits(self, terminal_harness) -> None:
        """Its content is painted after a frame, and nothing but an interval draws one while no key is typed."""
        harness, terminal = terminal_harness
        app = harness.app
        calls = 0
        shown: list[str] = []

        def toolbar() -> str:
            nonlocal calls
            calls += 1
            return f"call {calls}"

        app.main_session.bottom_toolbar = toolbar
        app.main_session.refresh_interval = 0.01

        def answer() -> None:
            wait_for(lambda: any("two" in row for row in terminal.screen.display))
            shown.append(terminal.screen.display[-1])
            wait_for(lambda: terminal.screen.display[-1] != shown[0], timeout=1)
            shown.append(terminal.screen.display[-1])
            harness.pipe.send_text("\r")

        with app._reserved_toolbar_context(), app._command_toolbar_context(), ThreadPoolExecutor() as executor:
            answered = executor.submit(answer)
            assert app.select(["one", "two"]) == "one"
            answered.result()
        assert shown[0].startswith("call")
        assert shown[1].startswith("call")
        assert shown[0] != shown[1]

    @pytest.mark.parametrize("mode", ["auto", "legacy"])
    def test_an_application_which_a_command_starts_has_a_prompt(self, terminal_harness, mode) -> None:
        """It is given the output of the application which started it, whose rows are reserved."""
        harness, terminal = terminal_harness

        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            with harness.app.suspend_bottom_toolbar():
                child = Cmd(allow_cli_args=False, bottom_toolbar_mode=mode)
                child.stdout = terminal
                # As it makes one for itself in a terminal, which the test's stdin is not
                child.main_session = PromptSession(bottom_toolbar="CHILD STATUS")
                harness.pipe.send_text("quit\n")
                with child._reserved_toolbar_context():
                    assert child.reserved_toolbar is None
                    assert child._read_raw_input("CHILD> ", child.main_session) == "quit"
            assert any(row.startswith("CHILD> quit") for row in terminal.screen.display)
            assert wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))

    @pytest.mark.parametrize("keys", ["\x03", "\x04"])
    def test_nested_input_interrupt_restores_bindings(self, terminal_harness, keys) -> None:
        harness, terminal = terminal_harness
        session = PromptSession(input=harness.pipe, output=harness.backend, bottom_toolbar="STATUS")
        original_output = session.app.output
        original_render = session.app.renderer.render
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            with pytest.raises((KeyboardInterrupt, EOFError)):
                harness.app._read_raw_input("Nested: ", session, pre_run=lambda: harness.pipe.send_text(keys))
            assert session.app.output is original_output
            assert session.app.renderer.render == original_render
            assert harness.app._command_toolbar.thread_is_alive
            assert terminal.screen.margins == pyte.screens.Margins(0, 22)
            assert terminal.screen.display[-1].startswith("STATUS")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX job control")
@pytest.mark.parametrize("owner", ["command", "prompt", "pager"])
def test_ctrl_z_releases_before_signaling_and_reacquires_after_resume(terminal_harness, monkeypatch, owner) -> None:
    harness, terminal = terminal_harness
    harness.app.main_session.enable_suspend = True
    stopped = threading.Event()
    seen = []

    def stop_process(pid, sig):
        # This is the actual key-binding -> run_in_terminal -> signal path. The signal is
        # replaced so the test runner never suspends itself or its parent process group.
        seen.append((pid, sig, terminal.screen.margins, harness.app.main_session.app.output.get_size()))
        assert harness.app.main_session.app._running_in_terminal
        resize(harness, terminal, 12, 80)
        stopped.set()

    monkeypatch.setattr("cmd2.command_toolbar.os.kill", stop_process)
    with harness.app._reserved_toolbar_context():
        original_suspend = harness.app.main_session.app.suspend_to_background
        if owner in ("command", "pager"):
            with harness.app._command_toolbar_context():
                display = harness.app._command_toolbar

                def suspend() -> None:
                    harness.pipe.send_text("\x1a")
                    assert stopped.wait(5)
                    display._call_in_ui(lambda: None)

                if owner == "pager":
                    assert run_pager(harness, terminal, while_open=suspend)
                else:
                    suspend()
                assert terminal.screen.margins == pyte.screens.Margins(0, 10)
                assert terminal.screen.display[-1].startswith("STATUS")
        else:
            ui = harness.app.main_session.app
            accepted = False

            def ready(app):
                nonlocal accepted
                if stopped.is_set() and not accepted:
                    accepted = True
                    harness.pipe.send_text("\n")

            ui.after_render += ready
            watchdog = threading.Timer(5, harness.pipe.close)
            watchdog.start()
            try:
                assert (
                    harness.app._read_raw_input(
                        "TEST> ", harness.app.main_session, pre_run=lambda: harness.pipe.send_text("\x1a")
                    )
                    == ""
                )
                assert stopped.is_set()
                assert terminal.screen.margins == pyte.screens.Margins(0, 10)
            finally:
                watchdog.cancel()
                watchdog.join()
                ui.after_render -= ready
        assert seen == [(0, signal.SIGTSTP, None, Size(24, 80))]
    assert terminal.screen.margins is None
    assert harness.app.main_session.app.suspend_to_background != original_suspend


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX termination handler")
def test_termination_unwinds_reserved_command_ownership(terminal_harness) -> None:
    harness, terminal = terminal_harness
    original_output = harness.app.main_session.app.output
    displays = []

    def terminate():
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            displays.append(harness.app._command_toolbar)
            harness.app.termination_signal_handler(signal.SIGTERM, None)

    with pytest.raises(SystemExit) as exit_info:
        terminate()
    assert exit_info.value.code == 128 + signal.SIGTERM
    assert not displays[0].thread_is_alive
    assert harness.app.main_session.app.output is original_output
    assert terminal.screen.margins is None


class TestPager:
    @pytest.mark.parametrize("action", ["resume", "output", "external"])
    def test_retained_startup_bar_is_cleared_before_output_or_external_handoff(self, terminal_harness, action) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            reserved = harness.app.reserved_toolbar
            with reserved.suspended(defer_band_clear=True):
                assert terminal.screen.display[-1].startswith("STATUS")
                if action == "output":
                    # Blank lines can scroll the retained bar without overwriting its text.
                    harness.app.stdout.write("\n" * 50)
                    harness.app.stdout.flush()
                elif action == "external":
                    with reserved.suspended():
                        assert terminal.screen.display[-1].strip() == ""
                else:
                    assert reserved.display._deferred_band is not None
            assert reserved.display._deferred_band is None
            # The command display keeps rendering on its own thread, so the bar it repaints
            # after the handoff can land a frame later than the resume itself.
            assert wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))
            history = ["".join(line[x].data for x in sorted(line)) for line in terminal.screen.history.top]
            assert not any("STATUS" in row for row in history)

    def test_toolbar_remains_visible_until_the_first_pager_frame_is_prepared(self, terminal_harness, monkeypatch) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            reserved = harness.app.reserved_toolbar
            display = harness.app._command_toolbar
            original_prepare = reserved.bridge.prepare
            seen = []

            def prepare(*args, **kwargs):
                frame = original_prepare(*args, **kwargs)
                if display._paging and frame is not None and not seen:
                    # Observe after the expensive layout work, before commit. Checking only
                    # the completed pager would miss the blank interval while a file loads.
                    seen.append(terminal.screen.display[-1])
                    assert display.app.output.get_size() == Size(24, 80)
                return frame

            monkeypatch.setattr(reserved.bridge, "prepare", prepare)
            assert run_pager(harness, terminal)
            assert seen
            assert seen[0].startswith("STATUS")
            assert reserved.display._deferred_band is None
            assert terminal.screen.display[-1].startswith("STATUS")

    def test_the_pager_is_drawn_on_the_alternate_screen(self, terminal_harness) -> None:
        """One switch to the alternate screen before the first page, and one back after the last.

        The pager used to be drawn on the main screen, over the command's earlier output, and
        left its last page and its key summary in the scrollback.
        """
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            assert run_pager(harness, terminal)
        emitted = terminal.getvalue()
        assert emitted.count("\x1b[?1049h") == 1
        assert emitted.count("\x1b[?1049l") == 1
        assert emitted.index("\x1b[?1049h") < emitted.index("row 000") < emitted.index("\x1b[?1049l")

    def test_the_pager_never_erases_its_screen_from_the_corner(self, terminal_harness) -> None:
        """iTerm2 keeps a screen which is erased from its top-left corner, the pager's included.

        The renderer erases from there when the pager closes and when the terminal is resized.
        Here the erase reaches the terminal through the reserved adapter, or replayed from a
        recorded frame.
        """
        harness, terminal = terminal_harness
        careful = command_toolbar.ERASE_DOWN_FROM_FIRST_COLUMN

        def resize() -> None:
            display = harness.app._command_toolbar
            before = terminal.getvalue().count(careful)
            display.app.loop.call_soon_threadsafe(display.app._on_resize)
            assert wait_for(lambda: terminal.getvalue().count(careful) > before)

        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            backend = harness.app.reserved_toolbar.display.terminal.output
            assert run_pager(harness, terminal, while_open=resize)
            # The terminal's own way of erasing is back once the pager has closed.
            assert "erase_down" not in vars(backend)
        emitted = terminal.getvalue()
        paged = emitted[emitted.index("\x1b[?1049h") : emitted.rindex("\x1b[?1049l")]
        assert paged.count("\x1b[J") >= 3
        assert paged.count("\x1b[J") == paged.count(careful)

    def test_the_pager_returns_to_the_alternate_screen_after_lending_the_terminal(self, terminal_harness) -> None:
        """What Ctrl-Z does: the renderer leaves the alternate screen, and has to enter it again."""
        harness, terminal = terminal_harness

        def lend_the_terminal() -> None:
            display = harness.app._command_toolbar

            def lend(app) -> None:
                # From a handler of the application's own, to be in its context.
                app.after_render -= lend
                run_in_terminal(lambda: None)

            display.app.after_render += lend
            display.app.invalidate()
            assert wait_for(lambda: terminal.getvalue().count("\x1b[?1049h") == 2)
            assert wait_for(lambda: terminal.getvalue().rindex("row 000") > terminal.getvalue().rindex("\x1b[?1049h"))

        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            assert run_pager(harness, terminal, while_open=lend_the_terminal)
        emitted = terminal.getvalue()
        assert emitted.count("\x1b[?1049h") == 2
        assert emitted.count("\x1b[?1049l") == 2

    @pytest.mark.parametrize("cursor_rule", ["xterm", "tmux"])
    @pytest.mark.parametrize("failure", [None, "clearing the old toolbar", "the switch", "after the switch", "a later page"])
    def test_a_first_page_which_fails_to_reach_the_terminal_is_not_drawn_on_the_main_screen(
        self, terminal_harness, monkeypatch, failure, cursor_rule
    ) -> None:
        """A first page which is only partly emitted must not be followed by one on the main screen.

        The renderer notes the switch to the alternate screen while the page is prepared. If
        the page then fails on its way to the terminal, nobody knows whether the switch was
        made. A renderer left believing it was draws the next page without it, over the
        command's earlier output, and leaves the page in the scrollback.

        The failure is before the switch, in the switch, after it, or in a later page, which
        has no switch of its own. With none, this is the control: what has to be true of the
        screen afterwards is the same.

        Recovery cannot know which screen the terminal is on, and terminals differ in where
        they put the cursor when told to leave the alternate screen while on the main one. An
        earlier visit to the alternate screen, as an earlier pager makes, left the cursor
        saved at the top of the screen, where one of them would put it back.
        """
        harness, terminal = terminal_harness
        terminal.screen.models_alternate_screen = True
        terminal.screen.cursor_after_a_leave_on_the_main_screen = cursor_rule
        terminal.write("\x1b[?1049h\x1b[?1049l")
        earlier = [f"earlier output {number}" for number in range(5)]
        failed: list[str] = []
        next_page: list[str] = []

        def rows() -> list[str]:
            return [row.rstrip() for row in terminal.screen.display]

        def fail_once(target: Any, name: str, when: Any = lambda *_args: True) -> None:
            real = getattr(target, name)

            def failing(*args: Any) -> Any:
                if not when(*args):
                    return real(*args)
                monkeypatch.setattr(target, name, real)
                failed.append(name)
                raise OSError("the terminal did not take it")

            monkeypatch.setattr(target, name, failing)

        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            reserved = harness.app.reserved_toolbar
            backend = reserved.display.terminal.output
            harness.app.stdout.write("".join(f"{line}\n" for line in earlier))
            harness.app.stdout.flush()
            assert wait_for(lambda: earlier[-1] in rows())
            first = rows().index(earlier[0])
            assert rows()[first : first + len(earlier)] == earlier
            above = rows()[: first + len(earlier)]

            if failure == "clearing the old toolbar":
                # Before the page is replayed: the bar kept on the main screen until then
                fail_once(reserved.display.terminal, "release_region", lambda geometry=None: geometry is not None)
            elif failure == "the switch":
                fail_once(backend, "enter_alternate_screen")
            elif failure == "after the switch":
                real_enter = backend.enter_alternate_screen

                def enter_and_fail_after() -> None:
                    monkeypatch.setattr(backend, "enter_alternate_screen", real_enter)
                    real_enter()
                    fail_once(backend, "write")

                monkeypatch.setattr(backend, "enter_alternate_screen", enter_and_fail_after)

            def a_later_page_is_drawn() -> bool:
                """Whether the top rows of the screen are in order and no longer the first page's."""
                top = rows()[:3]
                if terminal.screen.in_alternate_screen and re.fullmatch(r"row \d{3}", top[0]):
                    number = int(top[0].removeprefix("row "))
                    if number and top == [f"row {number + offset:03d}" for offset in range(3)]:
                        next_page[:] = top
                        return True
                return False

            def fail_the_next_page() -> None:
                fail_once(backend, "write")
                harness.pipe.send_text(" ")
                assert wait_for(lambda: bool(failed))
                # The page drawn after the one which failed is whole, and starts at the top. It
                # is waited for row by row: the screen is read here while it is being drawn.
                assert wait_for(a_later_page_is_drawn)

            while_open = fail_the_next_page if failure == "a later page" else None
            assert run_pager(harness, terminal, while_open=while_open), "the pager never drew its first page"
            assert len(failed) == (0 if failure is None else 1)
            assert bool(next_page) == (failure == "a later page")

            # The command's earlier output is where it was, and what it prints next follows it
            assert terminal.screen.in_alternate_screen is False
            harness.app.stdout.write("after the pager\n")
            harness.app.stdout.flush()
            assert wait_for(lambda: "after the pager" in rows())
            assert rows()[: len(above) + 1] == [*above, "after the pager"]
            scrolled_off = ["".join(line[x].data for x in sorted(line)) for line in terminal.screen.history.top]
            assert not any(row.startswith("row ") for row in [*scrolled_off, *rows()])
            assert wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))

        # On the wire, every row of the page was sent between a switch and the switch back
        emitted = terminal.getvalue()
        on_the_main_screen = re.sub(r"\x1b\[\?1049h.*?\x1b\[\?1049l", "", emitted, flags=re.DOTALL)
        assert "row 0" not in on_the_main_screen
        assert "row 0" in emitted

    def test_first_pager_frame_uses_full_geometry(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            display = harness.app._command_toolbar
            sizes = []

            def before_render(app):
                # A thread which is about to page registers in _paging first, and a frame of the
                # command display's own can be drawn between that and the pager's opening
                if display._open_pagers:
                    sizes.append(app.output.get_size())

            display.app.before_render += before_render
            try:
                assert run_pager(harness, terminal)
                assert sizes
                assert all(size == Size(24, 80) for size in sizes)
            finally:
                display.app.before_render -= before_render

    def test_a_line_left_unfinished_is_finished_before_the_pager_erases(self, terminal_harness) -> None:
        """The pager's first erase deletes whole lines from the cursor's row.

        A line of command output still in progress on that row would be deleted with them,
        before the pager has even switched to its own screen.
        """
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            bridge = harness.app.reserved_toolbar.bridge
            harness.app.stdout.write("Results: ")
            harness.app.stdout.flush()
            assert bridge.has_unfinished_command_output
            written = len(terminal.getvalue())
            assert run_pager(harness, terminal)

        # The line is ended before anything else reaches the terminal, the erase included.
        assert terminal.getvalue()[written:].startswith("\r\n")
        assert not bridge.has_unfinished_command_output

    @pytest.mark.parametrize("cursor_reported", [True, False])
    @pytest.mark.parametrize("end", ["", "\n"])
    def test_text_of_the_usable_height_does_not_open_a_pager(self, terminal_harness, end, cursor_reported) -> None:
        """The toolbar's row is not among the usable ones, and is not taken off them once more.

        Of the 23 above it, one is kept for the text's first line, which may continue an unfinished
        one, and one for the cursor if the text ends in a newline. That does not depend on whether the
        terminal has reported where its cursor is, which it may not have done as a command starts.
        """
        harness, terminal = terminal_harness
        fits = 22 - len(end)
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            display = harness.app._command_toolbar
            lines = [f"line {i:02d}" for i in range(fits + 1)]
            with (
                mock.patch.object(command_toolbar, "Pager", side_effect=ValueError("a pager opens")),
                mock.patch.object(type(display.app.renderer), "height_is_known", cursor_reported),
            ):
                assert display.page("\n".join(lines[:fits]) + end, chop=False) is True
                shown = terminal.screen.display[:fits]
                with pytest.raises(ValueError, match="a pager opens"):
                    display.page("\n".join(lines) + end, chop=False)
            assert [row.rstrip() for row in shown] == lines[:fits]
            assert terminal.screen.display[-1].startswith("STATUS")

    """The built-in pager renders a full screen of its own, so its frames must not be
    suppressed the way an ordinary command's empty frames are."""

    def test_abandoning_reservation_restores_legacy_display_and_routing(self, terminal_harness, monkeypatch) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            reserved = harness.app.reserved_toolbar
            display = harness.app._command_toolbar

            def paint(prepared):
                raise OSError("cannot paint toolbar")

            monkeypatch.setattr(reserved.painter, "paint", paint)

            def fail():
                reserved.refresh()
                reserved.refresh()

            display.app.loop.call_soon_threadsafe(fail)
            assert wait_for(lambda: not reserved.is_active)
            assert wait_for(lambda: display._proxy is not None)
            assert all(stream.serializer is None for stream in display._streams)
            harness.app.main_session.bottom_toolbar = "RECOVERED"
            display.app.invalidate()
            assert wait_for(lambda: terminal.screen.display[-1].startswith("RECOVERED"))
            harness.app.poutput("legacy output")
            assert wait_for(lambda: any("legacy output" in row for row in terminal.screen.display))
            assert terminal.screen.margins is None

    def test_abandoning_reservation_while_suspended_restores_the_legacy_display(self, terminal_harness) -> None:
        """The reservation can stop while the display is paused for a guest. There is no UI
        loop to switch the live layout on then, but the display must still come back as the
        legacy one -- filler, native toolbar, proxy -- rather than the empty reserved layout
        with no bridge behind it."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            reserved = harness.app.reserved_toolbar
            display = harness.app._command_toolbar
            with harness.app.suspend_bottom_toolbar():
                reserved.stop()
            assert reserved.bridge is None
            assert len(display._layout.container.children) == 3
            assert display._proxy is not None
            assert all(stream.serializer is None for stream in display._streams)
            harness.app.main_session.bottom_toolbar = "RECOVERED"
            display.app.invalidate()
            assert wait_for(lambda: any(row.startswith("RECOVERED") for row in terminal.screen.display))
            harness.app.poutput("legacy output")
            assert wait_for(lambda: any("legacy output" in row for row in terminal.screen.display))
        assert terminal.screen.margins is None

    def test_abandoning_reservation_while_the_pager_is_open_keeps_the_fallback_layout(self, terminal_harness) -> None:
        """The reservation can stop while the pager is on screen. Pager exit must put back the
        display's *current* layout -- the legacy one the fallback switched to -- not the
        reserved layout it saved on entry, or the toolbar stays absent after the pager."""
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            reserved = harness.app.reserved_toolbar
            display = harness.app._command_toolbar
            seen: dict[str, bool] = {}

            def stop_mid_page() -> None:
                emitted_before = len(terminal.getvalue())
                display.app.loop.call_soon_threadsafe(reserved.stop)
                assert wait_for(lambda: reserved.bridge is None)
                # The fallback must not drop out of the pager: its screen stays up, and the
                # native toolbar is visible on its bottom row while it is open. The emulator
                # does not model the alternate screen, so the flash a renderer reset would
                # cause is checked on the wire: the sequence that quits it is never sent.
                seen["toolbar"] = wait_for(lambda: terminal.screen.display[-1].startswith("STATUS"))
                seen["pager"] = terminal.screen.display[0].startswith("row 000")
                seen["stayed_in_pager"] = "\x1b[?1049l" not in terminal.getvalue()[emitted_before:]

            assert run_pager(harness, terminal, while_open=stop_mid_page)
            assert seen == {"toolbar": True, "pager": True, "stayed_in_pager": True}
            assert reserved.bridge is None
            assert len(display.app.layout.container.children) == 3
            # The fallback deferred during paging is finished once the pager closes: legacy
            # routing is in place -- the proxy installed, the reserved serializers gone -- so
            # later command output keeps the toolbar rather than scrolling it away.
            assert display._proxy is not None
            assert all(stream.serializer is None for stream in display._streams)
            output_rendered = threading.Event()

            def after_output_render(_app) -> None:
                # Proxy output precedes its asynchronous redraw. Inspect a completed frame,
                # not the transient screen between the write and the toolbar repaint.
                rows = terminal.screen.display
                if any("after the pager" in row for row in rows) and rows[-1].startswith("STATUS"):
                    output_rendered.set()

            display.app.after_render += after_output_render
            try:
                harness.app.poutput("after the pager")
                assert output_rendered.wait(5)
            finally:
                display.app.after_render -= after_output_render
            harness.app.main_session.bottom_toolbar = "RECOVERED"
            display.app.invalidate()
            assert wait_for(lambda: terminal.screen.display[-1].startswith("RECOVERED"))
        assert terminal.screen.margins is None

    def test_the_pager_draws_its_content_over_the_reserved_toolbar(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            assert run_pager(harness, terminal), "the pager never drew its content"
            # The toolbar is suppressed again for ordinary output once the pager has closed.
            assert harness.app.reserved_toolbar.bridge._render_suppressed is True
        assert terminal.screen.margins is None

    @pytest.mark.parametrize("quit_key", [False, True])
    @pytest.mark.parametrize("failure", ["erase", "request_absolute_cursor_position"])
    def test_pager_teardown_restores_the_display_even_if_leaving_raises(
        self, terminal_harness, monkeypatch, quit_key, failure
    ) -> None:
        """If the display cannot run the pager's exit on its own loop -- here the exit's erase
        raises -- page() must still put the display back itself. Left as the pager's, the
        full-screen flag and editing mode would carry into the next main prompt."""
        harness, terminal = terminal_harness
        created: list[Any] = []
        real_pager = command_toolbar.Pager

        def make_pager(*args: Any, **kwargs: Any) -> Any:
            pager = real_pager(*args, **kwargs)
            created.append(pager)
            return pager

        monkeypatch.setattr(command_toolbar, "Pager", make_pager)
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            display = harness.app._command_toolbar
            bindings = display.app.key_bindings
            editing_mode = display.app.editing_mode

            original = getattr(display.app.renderer, failure)
            forced_close = threading.Event()

            def exit_fails(**kwargs: Any) -> None:
                monkeypatch.setattr(display.app.renderer, failure, original)
                raise ValueError("exit failed")

            def drive() -> None:
                assert wait_for(lambda: terminal.screen.display[0].startswith("row 000"))
                monkeypatch.setattr(display.app.renderer, failure, exit_fails)
                if quit_key:
                    harness.pipe.send_text("q")
                    if not wait_for(created[0].closed.is_set, timeout=3):
                        forced_close.set()
                        display.pager_close_requested.set()
                else:
                    # Another reader wants the terminal, so page() closes the pager without a key
                    display.pager_close_requested.set()

            with ThreadPoolExecutor() as executor:
                future = executor.submit(drive)
                with pytest.raises(ValueError, match="exit failed"):
                    display.page(PAGER_BODY, chop=False)
                future.result(timeout=5)

            assert not forced_close.is_set(), "the quit callback failed to release page()"
            assert display.app.full_screen is False
            assert display.app.renderer.full_screen is False
            assert display.app.renderer._in_alternate_screen is False
            assert display.app.layout is display._layout
            assert display.app.key_bindings is display._bindings or display.app.key_bindings is bindings
            assert display.app.editing_mode is editing_mode
            assert harness.app.reserved_toolbar.bridge._render_suppressed is True
            harness.app.stdout.write("PARTIAL")
            harness.app.stdout.flush()
            display._call_in_ui(display.app._redraw)
            harness.app.stdout.write("END\n")
            harness.app.stdout.flush()
            assert any("PARTIALEND" in row for row in terminal.screen.display)

    def test_output_that_fits_is_printed_without_a_pager(self, terminal_harness) -> None:
        harness, terminal = terminal_harness
        with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
            harness.app._command_toolbar.page("one short line", chop=False)
            assert any(row.startswith("one short line") for row in terminal.screen.display)
            assert terminal.screen.display[-1].startswith("STATUS")


@pytest.fixture
def paging_harness(terminal_harness, monkeypatch):
    """A harness whose ppaged() finds an interactive terminal."""
    harness, terminal = terminal_harness
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(harness.app, "stdin", terminal)
    return harness, terminal


def pages(harness, title) -> bool:
    """Whether the last frame drawn was of the pager which shows a text with this title."""
    screen = harness.app.main_session.app.renderer._last_screen
    if screen is None or not harness.app.main_session.app.renderer.full_screen:
        return False
    return "".join(screen.data_buffer[0][column].char for column in range(len(title))) == title


class TestPagersOfSeveralThreads:
    """The rows belong to the first pager which opens until the last has closed, whichever thread that is on."""

    def test_suspending_the_toolbar_closes_them_and_the_rows_come_back(self, paging_harness) -> None:
        harness, terminal = paging_harness
        app = harness.app
        with app._reserved_toolbar_context(), app._command_toolbar_context(), ThreadPoolExecutor() as executor:
            region = terminal.screen.margins
            display = app._command_toolbar
            pagers = []
            try:
                for title in ("first", "second"):
                    pagers.append(executor.submit(app.ppaged, f"{title}\n{PAGER_BODY}"))
                    assert wait_for(lambda title=title: pages(harness, title))
                    assert terminal.screen.margins is None
                with app.suspend_bottom_toolbar():
                    for pager in pagers:
                        pager.result(timeout=5)
                    assert not display.app.is_running
                    assert terminal.screen.margins is None
            finally:
                if not all(pager.done() for pager in pagers):
                    display.pager_close_requested.set()
            assert terminal.screen.margins == region
            assert display.app.layout is display._layout
            assert app.reserved_toolbar.bridge._render_suppressed is True
            app.poutput("still here")
            assert any(row.startswith("still here") for row in terminal.screen.display)
            assert terminal.screen.display[-1].startswith("STATUS")

    def test_closing_the_one_on_top_leaves_the_rows_to_the_one_below(self, paging_harness) -> None:
        harness, terminal = paging_harness
        app = harness.app
        with app._reserved_toolbar_context(), app._command_toolbar_context(), ThreadPoolExecutor() as executor:
            region = terminal.screen.margins
            pagers = []
            try:
                for title in ("first", "second"):
                    pagers.append(executor.submit(app.ppaged, f"{title}\n{PAGER_BODY}"))
                    assert wait_for(lambda title=title: pages(harness, title))
                harness.pipe.send_text("q")
                pagers[1].result(timeout=5)
                assert wait_for(lambda: pages(harness, "first"))
                assert terminal.screen.margins is None
                harness.pipe.send_text("q")
                pagers[0].result(timeout=5)
            finally:
                if not all(pager.done() for pager in pagers):
                    app._command_toolbar.pager_close_requested.set()
            assert terminal.screen.margins == region
            assert terminal.screen.display[-1].startswith("STATUS")


class TestPagerWithoutTheCommandToolbar:
    """The pager can open a display of its own, which borrows the application that a reservation is bound to."""

    def test_the_external_pager_is_lent_the_rows_while_they_are_reserved(self, paging_harness) -> None:
        harness, terminal = paging_harness
        app = harness.app
        with app._reserved_toolbar_context():
            region = terminal.screen.margins
            seen = []
            with mock.patch("subprocess.Popen") as external:
                external.return_value.returncode = 0
                external.return_value.communicate.side_effect = lambda _: seen.append(terminal.screen.margins)
                app.ppaged(PAGER_BODY)
            assert region is not None
            assert seen == [None]
            assert terminal.screen.margins == region
            assert terminal.screen.display[-1].startswith("STATUS")

    def test_reserving_the_rows_closes_the_pager_of_another_thread(self, paging_harness) -> None:
        harness, terminal = paging_harness
        app = harness.app
        app.use_builtin_pager = True
        with ThreadPoolExecutor() as executor:
            paging = executor.submit(app.ppaged, PAGER_BODY)
            try:
                assert wait_for(lambda: pages(harness, "row 000"))
                with app._reserved_toolbar_context():
                    paging.result(timeout=5)
                    assert app._pager_display is None
                    assert app.reserved_toolbar.is_active
                    assert not app.main_session.app.full_screen
                    assert terminal.screen.display[-1].startswith("STATUS")
            finally:
                if not paging.done() and app._pager_display is not None:
                    app._pager_display.pager_close_requested.set()
        assert terminal.screen.margins is None


class TestToolbarCallback:
    def test_suspending_the_toolbar_there_keeps_the_rows(self, terminal_harness) -> None:
        """It hides nothing on the display's own thread, and the rows would be painted by the callback which gave them up."""
        harness, terminal = terminal_harness
        app = harness.app

        def suspend():
            with app.suspend_bottom_toolbar():
                return terminal.screen.margins

        with app._reserved_toolbar_context(), app._command_toolbar_context():
            region = terminal.screen.margins
            assert region is not None
            assert app._command_toolbar._call_in_ui(suspend) == region
            assert app._command_toolbar.is_active


class TestDisplayWhichFails:
    """It is reported once, as with legacy rendering, and the command's output goes on."""

    def test_while_the_command_runs(self, terminal_harness, capsys) -> None:
        harness, terminal = terminal_harness
        app = harness.app
        with app._reserved_toolbar_context(), app._command_toolbar_context():
            display = app._command_toolbar
            display.app.loop.call_soon_threadsafe(lambda: display.app.exit(exception=ValueError("broken display")))
            display._thread.join(5)
            assert not display.thread_is_alive
            assert capsys.readouterr().err.count("broken display") == 1
            app.poutput("after failure")
        assert "broken display" not in capsys.readouterr().err
        assert any(row.startswith("after failure") for row in terminal.screen.display)

    def test_as_the_command_ends(self, terminal_harness, monkeypatch, capsys) -> None:
        """The thread which stops the display reports the error then."""
        app = terminal_harness[0].app
        app_exited = command_toolbar.CommandToolbar._app_exited

        def app_exited_once_pausing(display) -> None:
            assert wait_for(lambda: display._pausing)
            app_exited(display)

        monkeypatch.setattr(command_toolbar.CommandToolbar, "_app_exited", app_exited_once_pausing)
        with app._reserved_toolbar_context(), app._command_toolbar_context():
            display = app._command_toolbar
            display.app.loop.call_soon_threadsafe(lambda: display.app.exit(exception=ValueError("broken display")))
            assert wait_for(lambda: display._error is not None)
        assert capsys.readouterr().err.count("broken display") == 1


def free_for_another_thread(lock) -> bool:
    """Whether the thread which draws the toolbar could take the terminal's lock."""

    def take() -> bool:
        if taken := lock._lock.acquire(timeout=1):
            lock._lock.release()
        return taken

    with ThreadPoolExecutor() as executor:
        return executor.submit(take).result(timeout=5)


class TestCtrlC:
    """An exception raised wherever the main thread is must not leave the terminal's lock held, or the rows with no owner."""

    @pytest.fixture
    def cmd2_handler(self, terminal_harness):
        """Have cmd2 handle SIGINT, as in cmdloop()."""
        original = signal.signal(signal.SIGINT, terminal_harness[0].app.sigint_handler)
        yield
        signal.signal(signal.SIGINT, original)

    @pytest.mark.usefixtures("cmd2_handler")
    def test_a_line_of_output_is_finished_first(self, terminal_harness, monkeypatch) -> None:
        harness, terminal = terminal_harness
        app = harness.app
        with app._reserved_toolbar_context(), app._command_toolbar_context():
            flush = harness.backend.flush
            held = []

            def interrupted_flush() -> None:
                if not held and threading.current_thread() is threading.main_thread():
                    signal.raise_signal(signal.SIGINT)
                    held.append(True)
                flush()

            monkeypatch.setattr(harness.backend, "flush", interrupted_flush)
            with pytest.raises(KeyboardInterrupt):
                app.poutput("a whole line")
            assert held == [True]
            assert terminal.screen.display[0].rstrip() == "a whole line"
            assert free_for_another_thread(app.reserved_toolbar.lock)

    @pytest.mark.usefixtures("cmd2_handler")
    @pytest.mark.parametrize("handoff", ["release_region_for_handoff", "reacquire_region_after_handoff"])
    def test_the_rows_are_handed_over_and_taken_back_whole(self, terminal_harness, monkeypatch, handoff) -> None:
        harness, terminal = terminal_harness
        app = harness.app
        with app._reserved_toolbar_context(), app._command_toolbar_context():
            region = terminal.screen.margins
            reserved = app.reserved_toolbar
            step = getattr(reserved.display, handoff)

            def interrupted(**kwargs: Any) -> None:
                signal.raise_signal(signal.SIGINT)
                step(**kwargs)

            monkeypatch.setattr(reserved.display, handoff, interrupted)
            with app.suspend_bottom_toolbar():
                assert terminal.screen.margins is None
            assert terminal.screen.margins == region
            assert app._command_toolbar.is_active
            assert free_for_another_thread(reserved.lock)

    @pytest.fixture
    def interrupted_lock(self, terminal_harness, monkeypatch):
        """Have a Ctrl-C arrive once the terminal's lock is held, and before anything is there to let go of it."""

        def interrupt(lock) -> list[bool]:
            interrupted: list[bool] = []
            real = lock._lock

            def acquire(*args: Any, **kwargs: Any) -> bool:
                taken = real.acquire(*args, **kwargs)
                if not interrupted and threading.current_thread() is threading.main_thread():
                    interrupted.append(True)
                    signal.raise_signal(signal.SIGINT)
                return taken

            monkeypatch.setattr(lock, "_lock", SimpleNamespace(acquire=acquire, release=real.release))
            return interrupted

        return interrupt

    @pytest.mark.usefixtures("cmd2_handler")
    @pytest.mark.parametrize("ask", ["prompt", "select"])
    def test_the_rows_are_taken_again_whole_as_a_prompt_begins(self, terminal_harness, interrupted_lock, ask) -> None:
        harness, terminal = terminal_harness
        app = harness.app
        with app._reserved_toolbar_context():
            region = terminal.screen.margins
            interrupted = interrupted_lock(app.reserved_toolbar.lock)
            if ask == "prompt":
                read_prompt(harness, terminal)
            else:
                harness.pipe.send_text("1\r")
                assert app.select(["one"], "TEST> ") == "one"
            assert interrupted
            assert terminal.screen.margins == region
            assert free_for_another_thread(app.reserved_toolbar.lock)

    @pytest.mark.usefixtures("cmd2_handler")
    def test_the_rows_are_given_back_as_the_loop_ends(self, terminal_harness, monkeypatch) -> None:
        harness, terminal = terminal_harness
        app = harness.app
        with app._reserved_toolbar_context():
            reserved = app.reserved_toolbar
            close = reserved._job_control_stack.close

            def interrupted_close() -> None:
                signal.raise_signal(signal.SIGINT)
                close()

            monkeypatch.setattr(reserved._job_control_stack, "close", interrupted_close)
        assert terminal.screen.margins is None
        assert app.main_session.app.output is harness.backend
        assert app.reserved_toolbar is None

    @pytest.mark.usefixtures("cmd2_handler")
    def test_a_redirected_command_adds_no_blank_line(self, terminal_harness, monkeypatch, tmp_path) -> None:
        """The terminal shows no ^C while the toolbar is displayed, so there is no line to end."""
        harness, terminal = terminal_harness
        app = harness.app

        def do_interrupted(_: object) -> None:
            signal.raise_signal(signal.SIGINT)

        monkeypatch.setattr(app, "do_interrupted", do_interrupted, raising=False)
        with app._reserved_toolbar_context(), app._command_toolbar_context():
            row = terminal.screen.cursor.y
            app.onecmd_plus_hooks(f"interrupted > {su.quote(str(tmp_path / 'output.txt'))}")
            assert terminal.screen.cursor.y == row


class OnePlace(list):
    """Savepoints for a screen which keeps only the cursor saved last."""

    def append(self, saved: Any) -> None:
        self[:] = [saved]

    def pop(self, _index: int = -1) -> Any:
        return copy.deepcopy(self[-1])


class TestSavedCursor:
    """A terminal has one place for a saved cursor, which a command and the toolbar would both use."""

    @pytest.fixture
    def saving_harness(self, terminal_harness):
        """An application whose terminal keeps the cursor saved last, as a real one does, and pyte does not."""
        harness, terminal = terminal_harness
        terminal.screen.savepoints = OnePlace()
        contents = iter(range(1000))
        harness.app.main_session.bottom_toolbar = lambda: f"STATUS {next(contents)}"
        return harness, terminal

    @staticmethod
    def refresh(app) -> None:
        app._command_toolbar._call_in_ui(app.reserved_toolbar.refresh)

    @pytest.mark.parametrize(("save", "restore"), [("\x1b7", "\x1b8"), ("\x1b[s", "\x1b[u")])
    def test_a_command_goes_back_to_where_it_was(self, saving_harness, save, restore) -> None:
        """As a shell script does which saves the cursor once, and goes back to it for each step it shows."""
        harness, terminal = saving_harness
        app = harness.app
        terminal.write = lambda data: EmulatedTerminal.write(
            terminal, data.replace("\x1b[s", "\x1b7").replace("\x1b[u", "\x1b8")
        )  # pyte knows only the first two
        with app._reserved_toolbar_context():
            with app._command_toolbar_context():
                app.stdout.write(f"A{save}")
                self.refresh(app)
                for step in (10, 20, 30):
                    app.stdout.write(f"{restore}{step}%")
                    self.refresh(app)
                assert terminal.screen.display[0].rstrip() == "A30%"
            shown = terminal.screen.display[-1]
            read_prompt(harness, terminal)
            # Only the command had to do without
            assert terminal.screen.display[-1] != shown
            with app._command_toolbar_context():
                shown = terminal.screen.display[-1]
                self.refresh(app)
                assert terminal.screen.display[-1] != shown

    @pytest.mark.parametrize("taken_again", ["another program", "a resize", "a pager"])
    def test_it_is_lost_once_the_rows_are_taken_again(self, saving_harness, taken_again) -> None:
        """That saves the cursor as well, so the command has nothing left which the toolbar could take from it."""
        harness, terminal = saving_harness
        app = harness.app
        with app._reserved_toolbar_context(), app._command_toolbar_context():
            app.stdout.write("A\x1b7")
            if taken_again == "a pager":
                assert run_pager(harness, terminal)
            elif taken_again == "a resize":
                resize(harness, terminal, 30, 80)
                app.stdout.write("B\n")
            else:
                with app.suspend_bottom_toolbar():
                    pass
            self.refresh(app)
            shown = terminal.screen.display[-1]
            assert shown.startswith("STATUS")
            self.refresh(app)
            assert terminal.screen.display[-1] != shown


def test_no_mode_is_left_on_for_another_program(terminal_harness) -> None:
    """A shell without support for it would show what brackets a paste, and so would one which cmd2 exits to."""
    harness, terminal = terminal_harness
    bracketed_paste = 2004 << 5  # as pyte keeps a private mode
    with harness.app._reserved_toolbar_context():
        with harness.app._command_toolbar_context():
            for _ in range(3):
                with harness.app.suspend_bottom_toolbar():
                    assert bracketed_paste not in terminal.screen.mode
        assert bracketed_paste not in terminal.screen.mode
