"""One, two and three reserved rows, through every change of the terminal's owner.

The other modules take one row for granted. These tests are of what depends on how many there
are: where the region ends, how short a terminal may be, that the rows are given up and taken
back together, and that each line of the toolbar stays on the row which is its own.
"""

import itertools
import re
import signal
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pyte
import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.shortcuts import PromptSession

from cmd2 import command_toolbar
from cmd2 import rich_utils as ru
from cmd2.toolbar import prompt_toolkit_bridge
from cmd2.toolbar_mode import ToolbarMode

from .support import ApplicationHarness
from .test_integration_terminal import EmulatedTerminal, OnePlace, resize, run_pager, wait_for

COUNTS = [1, 2, 3]


class Rows:
    """An application with a number of reserved rows, on a terminal which the test can look at."""

    def __init__(self, lines: int, rows: int = 24, *, mode: str = "reserved") -> None:
        self.lines = lines
        self.content = "\n".join(self.names)
        self.harness = ApplicationHarness(mode=mode, rows=rows, toolbar=lambda: self.content, lines=lines)
        self.app = self.harness.app
        self.terminal = EmulatedTerminal(rows, self.harness.pipe.send_text)
        self.harness.stream = self.harness.backend.stdout = self.app.stdout = self.terminal

    @property
    def names(self) -> list[str]:
        """What the toolbar shows, one line for each row."""
        return [f"BAR {number}" for number in range(1, self.lines + 1)]

    @property
    def shown(self) -> list[str]:
        """The rows of the whole screen, without what pads them."""
        return [row.rstrip() for row in self.terminal.screen.display]

    @property
    def band(self) -> list[str]:
        """The rows at the bottom which are the toolbar's."""
        return self.shown[-self.lines :]

    @property
    def scrolled_off(self) -> list[str]:
        """The rows in the terminal's history."""
        return ["".join(line[x].data for x in sorted(line)).rstrip() for line in self.terminal.screen.history.top]

    def is_reserved(self, rows: int) -> bool:
        """Whether exactly this many rows are withheld at the bottom of a terminal of this height, and are painted."""
        display = self.app.reserved_toolbar.display
        return (
            self.terminal.screen.margins == pyte.screens.Margins(0, rows - self.lines - 1)
            and display.geometry is not None
            and display.geometry.reserved_rows == self.lines
            and self.app.main_session.app.output.get_size().rows == rows - self.lines
            and self.band == self.names
        )

    def write(self, text: str) -> None:
        """Write as a command does."""
        self.app.stdout.write(text)
        self.app.stdout.flush()

    def resize(self, rows: int, columns: int = 80) -> None:
        """Resize during a command, and have the display hear of it now."""
        resize(self.harness, self.terminal, rows, columns)
        display = self.app._command_toolbar
        display._call_in_ui(display.app._on_resize)

    def resize_before(self, output: str, rows: int, columns: int = 80) -> None:
        """Resize while output is on its way, and have the display hear of it once that has arrived.

        The size was the old one when cmd2 looked at it and wrote, and the new one by the time the terminal
        got to what was written.
        """
        self.terminal.screen.resize(lines=rows, columns=columns)
        self.terminal.screen.set_margins()
        self.write(output)
        self.resize(rows, columns)

    def read_prompt(self, text: str = "next") -> str:
        """Answer a main prompt once the terminal has reported where it is."""
        ui = self.app.main_session.app
        sent = False

        def ready(app) -> None:
            nonlocal sent
            if not sent and app.renderer._min_available_height > 0:
                sent = True
                self.harness.pipe.send_text(text + "\n")

        ui.after_render += ready
        watchdog = threading.Timer(5, self.harness.pipe.close)
        watchdog.daemon = True
        watchdog.start()
        try:
            return self.app._read_raw_input("TEST> ", self.app.main_session)
        finally:
            watchdog.cancel()
            watchdog.join()
            ui.after_render -= ready


@pytest.fixture
def make_rows():
    """Make applications which are closed when the test is over."""
    made: list[Rows] = []

    def make(*args, **kwargs) -> Rows:
        made.append(Rows(*args, **kwargs))
        return made[-1]

    yield make
    for rows in made:
        rows.harness.close()


@pytest.mark.parametrize("lines", COUNTS)
class TestOwners:
    def test_prompts_and_commands_leave_the_rows_alone(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            for _ in range(2):
                assert rows.read_prompt() == "next"
                assert rows.is_reserved(24)
                with rows.app._command_toolbar_context():
                    rows.write("".join(f"out {number}\n" for number in range(40)))
                    assert rows.is_reserved(24)
                    assert rows.shown[24 - lines - 2] == "out 39"
        # All of them are given back, and none was ever scrolled up into the output
        assert rows.terminal.screen.margins is None
        assert not [row for row in rows.shown + rows.scrolled_off if "BAR" in row]
        assert [row for row in rows.scrolled_off + rows.shown if row.startswith("out")] == [
            f"out {number}" for number in range(40)
        ] * 2

    def test_output_which_ends_without_a_newline_is_kept_above_the_next_prompt(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                rows.write("out\n" * (24 - lines - 1) + "PARTIAL")
                assert rows.shown[24 - lines - 1] == "PARTIAL"
            rows.read_prompt()
            assert "PARTIAL" in rows.shown[: 24 - lines]
            assert rows.is_reserved(24)

    @pytest.mark.parametrize("kind", ["input", "secret", "select"])
    def test_a_prompt_of_a_command_keeps_them(self, make_rows, lines, kind) -> None:
        rows = make_rows(lines)
        seen = []

        def ready(app) -> None:
            if not seen and app.renderer._min_available_height > 0:
                seen.append(rows.is_reserved(24))
                rows.harness.pipe.send_text("1\r")

        def make_session(*args, **kwargs):
            session = PromptSession(*args, **kwargs)
            session.app.after_render += ready
            return session

        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            watchdog = threading.Timer(5, rows.harness.pipe.close)
            watchdog.start()
            try:
                if kind == "select":
                    create = command_toolbar.Application.__init__

                    def init(app, *args, **kwargs) -> None:
                        create(app, *args, **kwargs)
                        app.after_render += ready

                    with mock.patch.object(command_toolbar.Application, "__init__", init):
                        assert rows.app.select(["one", "two"]) == "one"
                else:
                    with mock.patch("cmd2.cmd2.PromptSession", make_session):
                        ask = rows.app.read_input if kind == "input" else rows.app.read_secret
                        assert ask("Value: ") == "1"
            finally:
                watchdog.cancel()
                watchdog.join()
            assert seen == [True]
            assert wait_for(lambda: rows.is_reserved(24))

    def test_the_pager_gives_them_back(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        sizes = []
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("before\n")

            def look() -> None:
                sizes.append(rows.app.main_session.app.output.get_size())
                # The pager has the whole screen, and draws the same toolbar below its text
                assert rows.terminal.screen.margins is None
                assert wait_for(lambda: rows.band == rows.names)

            assert run_pager(rows.harness, rows.terminal, while_open=look)
            assert sizes == [Size(rows=24, columns=80)]
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("after\n")
            assert rows.is_reserved(24)

    @pytest.mark.parametrize("cursor_reported", [True, False])
    @pytest.mark.parametrize("end", ["", "\n"])
    def test_text_which_fits_above_them_opens_no_pager(self, make_rows, lines, end, cursor_reported) -> None:
        """They are left out of the terminal's size, and are not to be left out twice.

        One row is kept for the text's first line, which may continue an unfinished one, and one
        for the cursor if the text ends in a newline.
        """
        rows = make_rows(lines)
        fits = 24 - lines - 1 - len(end)
        text = [f"line {number:02d}" for number in range(fits + 1)]
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            display = rows.app._command_toolbar
            with (
                mock.patch.object(command_toolbar, "Pager", side_effect=ValueError("a pager opens")),
                mock.patch.object(type(display.app.renderer), "height_is_known", cursor_reported),
            ):
                assert display.page("\n".join(text[:fits]) + end, chop=False)
                assert rows.shown[:fits] == text[:fits]
                assert rows.is_reserved(24)
                with pytest.raises(ValueError, match="a pager opens"):
                    display.page("\n".join(text) + end, chop=False)

    def test_another_program_gets_all_of_the_screen(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("before\n")
            with rows.app.suspend_bottom_toolbar():
                assert rows.terminal.screen.margins is None
                assert not [row for row in rows.shown if "BAR" in row]
                # It scrolls the whole screen, and leaves the cursor on the last row
                rows.terminal.write("".join(f"guest {number}\n" for number in range(30)) + "guest end")
            assert wait_for(lambda: rows.is_reserved(24))
            assert rows.shown[24 - lines - 1] == "guest end"
            assert not [row for row in rows.scrolled_off if "BAR" in row]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX job control")
    def test_ctrl_z_gives_them_to_the_shell(self, make_rows, monkeypatch, lines) -> None:
        rows = make_rows(lines)
        rows.app.main_session.enable_suspend = True
        stopped = threading.Event()
        seen = []

        def stop_process(pid: int, sig: int) -> None:
            seen.append((sig, rows.terminal.screen.margins, [row for row in rows.shown if "BAR" in row]))
            # The window can be another size by the time the job is resumed
            resize(rows.harness, rows.terminal, 12, 80)
            stopped.set()

        monkeypatch.setattr("cmd2.command_toolbar.os.kill", stop_process)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.harness.pipe.send_text("\x1a")
            assert stopped.wait(5)
            rows.app._command_toolbar._call_in_ui(lambda: None)
            assert seen == [(signal.SIGTSTP, None, [])]
            assert wait_for(lambda: rows.is_reserved(12))

    @pytest.mark.parametrize("error", [None, KeyboardInterrupt, SystemExit])
    def test_they_are_given_back_however_the_loop_ends(self, make_rows, lines, error) -> None:
        rows = make_rows(lines)

        def run() -> None:
            with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
                rows.write("done\n")
                if error is not None:
                    raise error

        if error is None:
            run()
        else:
            with pytest.raises(error):
                run()
        assert rows.terminal.screen.margins is None
        assert [row for row in rows.shown if row] == ["done"]


@pytest.mark.parametrize("lines", COUNTS)
class TestHeights:
    """Two rows have to be left for everything else, or none are reserved: never fewer than asked for."""

    @pytest.mark.parametrize("left", [1, 2, 3])
    def test_a_loop_on_a_short_terminal(self, make_rows, lines, left) -> None:
        rows = make_rows(lines, lines + left)
        with rows.app._reserved_toolbar_context():
            assert rows.app.reserved_toolbar.is_active is (left >= 2)
            rows.read_prompt()
            with rows.app._command_toolbar_context():
                rows.write("one\ntwo\n")
                if left >= 2:
                    assert rows.is_reserved(lines + left)
                else:
                    assert rows.terminal.screen.margins is None
                    assert rows.app.main_session.app.output.get_size().rows == lines + left
        assert rows.terminal.screen.margins is None

    @pytest.mark.parametrize("partial", ["", "PARTIAL"])
    def test_a_command_on_a_terminal_which_shrinks_and_grows(self, make_rows, lines, partial) -> None:
        rows = make_rows(lines, lines + 3)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write(partial)
            for left in (2, 1, 2, 3, 1, 3, 20, 1, 2):
                rows.resize(lines + left)
                assert rows.app.reserved_toolbar.is_active is (left >= 2)
                if left >= 2:
                    assert wait_for(lambda left=left: rows.is_reserved(lines + left))
                else:
                    assert rows.terminal.screen.margins is None
                if partial:
                    assert any(row.startswith(partial) for row in rows.shown)
            rows.write(" COMPLETE\n")
            assert any(row.startswith(partial + " COMPLETE") for row in rows.shown)
            assert rows.is_reserved(lines + 2)

    @pytest.mark.parametrize("left", [2, 3, 10])
    @pytest.mark.parametrize("output", ["", "partial", "done\n", "done\npartial"])
    def test_a_quiet_command_leaves_none_of_them_behind_on_the_way_back(self, make_rows, lines, left, output) -> None:
        """What a terminal which became too short for the rows still shows of them is not output, and is not to stay."""
        rows = make_rows(lines, lines + 2)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write(output)
            rows.resize(lines + 1)
            assert not rows.app.reserved_toolbar.is_active
            rows.resize(lines + left)
            assert wait_for(lambda: rows.is_reserved(lines + left))
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row] == output.split()

    @pytest.mark.parametrize("ahead", ["", "late", "late\n"])
    def test_output_in_a_terminal_too_short_for_them_is_not_written_over_them(self, make_rows, lines, ahead) -> None:
        rows = make_rows(lines, lines + 2)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("early\n")
            rows.resize_before(ahead, lines + 1)
            after = "".join(f" {number}\n" for number in range(5))
            for line in after.splitlines(keepends=True):
                rows.write(line)
            written = ("early\n" + ahead + after).splitlines()
            assert [row for row in rows.scrolled_off + rows.shown if row] == written

    @pytest.mark.parametrize("ahead", ["", "late", "late\n"])
    @pytest.mark.parametrize("height", [25, 30])
    def test_a_taller_window_keeps_nothing_of_the_old_rows(self, make_rows, lines, height, ahead) -> None:
        """They are above the new ones, or partly under them, and output goes on from where it was.

        A terminal sets its scroll region back to the whole screen when it is resized, so a line
        which the command wrote just before that leaves the cursor on the first old row.
        """
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            before = "".join(f"out {number}\n" for number in range(40))
            rows.write(before)
            rows.resize_before(ahead, height)
            assert wait_for(lambda: rows.is_reserved(height))
            rows.write("end\n")
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row] == (before + ahead + "end").split("\n")

    def test_a_width_alone_clips_each_line_again(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        rows.content = "\n".join(f"{name} " + "x" * 40 for name in rows.names)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.band == rows.content.split("\n"))
            rows.resize(24, 20)
            assert wait_for(lambda: rows.band == [f"{name} " + "x" * 13 + "…" for name in rows.names])
            assert rows.terminal.screen.margins == pyte.screens.Margins(0, 24 - lines - 1)
            rows.resize(24, 80)
            assert wait_for(lambda: rows.band == rows.content.split("\n"))


@pytest.mark.parametrize("lines", COUNTS)
class TestResizedBetweenWrites:
    """Output which comes after a resize that nothing has told cmd2 about.

    The terminal has set its scroll region back to the whole screen. On Windows no signal says so,
    and the size is only looked at twice a second.
    """

    @pytest.mark.parametrize(("height", "width"), [(16, 80), (32, 80), (24, 60), (24, 110)])
    @pytest.mark.parametrize("partial", ["", "in progress "])
    def test_it_keeps_off_the_toolbar(self, make_rows, monkeypatch, lines, height, width, partial) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("".join(f"old {number}\n" for number in range(30)) + partial)
            display = rows.app._command_toolbar
            # Neither the signal nor the poll: the next write is the first to find out
            monkeypatch.setattr(display.app, "invalidate", lambda: None)
            resize(rows.harness, rows.terminal, height, width)
            rows.write("new 0\n")
            assert rows.terminal.screen.margins == pyte.screens.Margins(0, height - lines - 1)
            rows.write("".join(f"new {number}\n" for number in range(1, 40)))
            monkeypatch.undo()
            display._call_in_ui(rows.app.reserved_toolbar.refresh)
            assert rows.is_reserved(height)
            expected = [f"old {number}" for number in range(30)] + [f"{partial}new 0"]
            expected += [f"new {number}" for number in range(1, 40)]
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row] == expected

    def test_it_is_written_even_if_the_terminal_cannot_be_measured(self, make_rows, monkeypatch, lines) -> None:
        """A resize is the toolbar's to deal with, and is no reason for a command to lose its output."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            terminal = rows.app.reserved_toolbar.display.terminal
            with monkeypatch.context() as patched:
                patched.setattr(terminal, "physical_size", mock.Mock(side_effect=OSError("no size")))
                rows.write("still here\n")
            assert "still here" in rows.shown


@pytest.mark.parametrize("lines", COUNTS)
class TestDraggedDuringOutput:
    """The edge of the window is dragged while a command prints, and only some of the steps are told of.

    iTerm2 resizes its screen at each step, which sets the scroll region back to the whole screen. It
    tells the application no more often than every 0.2 seconds, and the terminal has its old size until then.
    """

    DRAGS = (
        [(23, 80), (22, 80), (21, 80), (20, 80)],
        [(25, 80), (26, 80), (27, 80), (28, 80)],
        [(24, 78), (24, 76), (24, 74), (24, 72)],
        [(24, 82), (24, 84), (24, 86), (24, 88)],
    )

    @pytest.fixture(autouse=True)
    def clock(self, monkeypatch) -> SimpleNamespace:
        """Time stands still, so that all of a test is soon after its resize, however slow the computer is."""
        clock = SimpleNamespace(now=time.monotonic())
        monkeypatch.setattr(prompt_toolkit_bridge, "monotonic", lambda: clock.now)
        return clock

    @staticmethod
    def drag_on(rows: Rows, height: int, width: int) -> None:
        """Make one more step which nothing tells of."""
        rows.terminal.screen.resize(lines=height, columns=width)
        rows.terminal.screen.set_margins()

    @pytest.mark.parametrize("drag", DRAGS, ids=["shorter", "taller", "narrower", "wider"])
    @pytest.mark.parametrize("writes", [["{}\n"], ["{}", "\n"], ["{}\n{}\n{}\n"]], ids=["lines", "ends apart", "several"])
    @pytest.mark.parametrize("back", [False, True], ids=["", "rows come back"])
    def test_no_line_is_written_over_the_toolbar(self, make_rows, lines, drag, writes, back) -> None:
        rows = make_rows(lines)
        rows.terminal.screen.brings_rows_back = back
        # To the right of all that the command prints, which would hide it otherwise
        rows.content = "\n".join(name.rjust(60) for name in rows.names)
        numbers = itertools.count()
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():

            def write_some() -> None:
                for _ in range(4):
                    for write in writes:
                        rows.write(re.sub("{}", lambda _: f"out {next(numbers)}", write))

            for _ in range(8):
                write_some()
            rows.resize(*drag[0])
            assert wait_for(lambda: rows.band == rows.content.split("\n"))
            for step in drag[1:]:
                self.drag_on(rows, *step)
                write_some()
                # It is drawn again with the output, and not some time after it
                assert rows.band == rows.content.split("\n")
            rows.resize(*drag[-1])
            write_some()
            assert wait_for(lambda: rows.band == rows.content.split("\n"))
            assert rows.terminal.screen.margins == pyte.screens.Margins(0, drag[-1][0] - lines - 1)
            shown = [row for row in rows.scrolled_off + rows.shown[:-lines] if row]
            assert shown == [f"out {number}" for number in range(next(numbers))]

    @pytest.mark.parametrize("steps", [1, 2])
    def test_a_line_is_not_written_over_the_toolbar_which_the_cursor_was_put_on(self, make_rows, lines, steps) -> None:
        """Windows Terminal can move everything up as its window gets shorter, but for the cursor.

        That is on a row of the old toolbar then. The display hears of each step but the last, so that the
        write finds the size which it expects.
        """
        rows = make_rows(lines)
        rows.content = "\n".join(name.rjust(60) for name in rows.names)
        screen = rows.terminal.screen
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            for number in range(30):
                rows.write(f"out {number}\n")
            for step in range(steps):
                rows.resize(23 - step)
                assert wait_for(lambda: rows.band == rows.content.split("\n"))
            row = screen.cursor.y
            screen.history.top.append(screen.buffer.pop(0))
            for y in sorted(screen.buffer):
                screen.buffer[y - 1] = screen.buffer.pop(y)
            self.drag_on(rows, screen.lines - 1, 80)
            screen.cursor.y = row
            assert "BAR 1" in rows.shown[row]
            rows.write("out 30\n")
            rows.write("out 31\n")
            assert rows.band == rows.content.split("\n")
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row] == [f"out {number}" for number in range(32)]

    def test_output_is_written_even_if_the_toolbar_cannot_be_drawn_again(self, make_rows, monkeypatch, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.resize(23)
            failing = mock.Mock(side_effect=OSError("no toolbar"))
            with monkeypatch.context() as patched:
                patched.setattr(rows.app.reserved_toolbar.bridge, "_band_lost_handler", failing)
                rows.write("still here\n")
            assert failing.called
            assert "still here" in rows.shown
            assert wait_for(lambda: rows.is_reserved(23))

    @pytest.mark.parametrize(
        "pieces",
        [["\x1b[3", "1mred\x1b[0m\n"], list("\x1b[31mred\x1b[0m\n"), ["\x1b[3", "1mr\x1b7old", "\x1b8ed\x1b[K\n"]],
        ids=["halves", "bytes", "and saves the cursor"],
    )
    def test_a_color_which_comes_in_pieces_stays_whole(self, make_rows, lines, pieces) -> None:
        rows = make_rows(lines)
        rows.terminal.screen.savepoints = OnePlace()
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.resize(23)
            for piece in pieces:
                rows.write(piece)
                rows.app._command_toolbar._call_in_ui(rows.app.reserved_toolbar.refresh)
            assert "red" in rows.shown

    @pytest.mark.parametrize("noticed", ["earlier", "by the write"])
    def test_the_cursor_which_the_command_saved_is_left_alone(self, make_rows, lines, noticed) -> None:
        """Taking the rows again takes the place of it, and the command is still to go back to it."""
        rows = make_rows(lines)
        rows.terminal.screen.savepoints = OnePlace()
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            if noticed == "earlier":
                rows.resize(23)
                assert wait_for(lambda: rows.is_reserved(23))
            else:
                resize(rows.harness, rows.terminal, 23, 80)
            rows.write("step \x1b71")
            assert rows.terminal.screen.margins == pyte.screens.Margins(0, 23 - lines - 1)
            for step in (2, 3, 4):
                rows.write(f"\x1b8{step}")
            assert "step 4" in rows.shown

    def test_a_resize_is_not_acted_on_again_by_a_thread_which_had_to_wait(self, make_rows, monkeypatch, lines) -> None:
        """The display's thread notices a resize too, and can get its turn once the command has saved the cursor."""
        rows = make_rows(lines)
        rows.terminal.screen.savepoints = OnePlace()
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            bridge = rows.app.reserved_toolbar.bridge
            transaction = bridge._lock.transaction
            waits = iter([True])

            def let_the_command_go_first(operation: str, **kwargs: Any) -> Any:
                if operation == "resize" and next(waits, False):
                    resize(rows.harness, rows.terminal, 23, 80)
                    rows.write("step \x1b71")
                return transaction(operation, **kwargs)

            monkeypatch.setattr(bridge._lock, "transaction", let_the_command_go_first)
            bridge.reconfigure_if_resized()
            rows.write("\x1b82")
            assert "step 2" in rows.shown

    @pytest.mark.parametrize("size", [(24, 78), (23, 80)], ids=["narrower", "shorter"])
    @pytest.mark.parametrize("length", [1, 7, 39])
    def test_a_long_line_which_comes_in_pieces_is_all_there(self, make_rows, lines, size, length) -> None:
        """After a full row, the terminal starts another for the next character, and forgets to if the cursor is moved."""
        rows = make_rows(lines)
        text = "abcdefghijklmnopqrstuvwxyz" * 10
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.resize(*size)
            for start in range(0, len(text), length):
                rows.write(text[start : start + length])
            assert "".join(rows.shown[:-lines]) == text
            rows.write("\n")
            assert rows.band == rows.names

    @pytest.mark.parametrize("first", ["\x1b[1A\n", "\x1b[2J\x1b[H"], ids=["up", "home"])
    def test_none_of_the_old_toolbar_is_left_by_a_command_which_once_moved_the_cursor(self, make_rows, lines, first) -> None:
        """The row which output moves on to is cleared of it, unless the command has been there before."""
        rows = make_rows(lines)
        rows.content = "\n".join(name.rjust(60) for name in rows.names)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            for number in range(30):
                rows.write(f"line {number}\n")
            rows.write(first)
            for number in range(30, 60):
                rows.write(f"line {number}\n")
            rows.resize_before("line 60\n", 28)
            for number in range(61, 64):
                rows.write(f"line {number}\n")
            assert [row for row in rows.shown[:-lines] if "BAR" in row] == []

    def test_output_is_as_the_command_wrote_it_once_the_drag_is_over(self, make_rows, clock, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.resize(23)
            assert wait_for(lambda: rows.is_reserved(23))
            clock.now += 1
            written = len(rows.terminal.getvalue())
            rows.write("one\n")
            assert rows.terminal.getvalue()[written:] == "one\n"


class TestLinesInPieces:
    """A long line is written a piece at a time, and the toolbar is drawn again after each of them."""

    @staticmethod
    def shown_after(rows: Rows, pieces: list[str]) -> list[str]:
        """Write as a command whose toolbar changes all the time, and tell what is on the screen above it."""
        contents = itertools.count()
        rows.app.main_session.bottom_toolbar = lambda: f"BAR {next(contents)}"
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            for piece in pieces:
                rows.write(piece)
                rows.app._command_toolbar._call_in_ui(rows.app.reserved_toolbar.refresh)
            return [row for row in rows.shown[:-1] if row]

    @pytest.mark.parametrize("length", [1, 7, 40, 80, 200])
    @pytest.mark.parametrize("color", ["", "\x1b[31m"], ids=["plain", "colored"])
    def test_none_of_it_is_lost(self, make_rows, length, color) -> None:
        text = "abcdefghijklmnopqrstuvwxyz" * 10
        shown = self.shown_after(make_rows(1), [color + text[at : at + length] for at in range(0, len(text), length)])
        assert shown == [text[:80], text[80:160], text[160:240], text[240:]]

    def test_none_of_one_with_wide_characters_is_lost(self, make_rows) -> None:
        text = "ab広い画面cd" * 20
        assert re.sub(r"\s", "", "".join(self.shown_after(make_rows(1), list(text)))) == text

    @pytest.mark.parametrize(
        ("pieces", "expected"),
        [
            # The end of the row is not where it would be if what is not shown took room
            (["\x1b[1m" + "x" * 78 + "\x1b(B\x1b[m", "yz"], ["x" * 78 + "yz"]),
            (["x" * 40 + "\x1b(B\x1b[m" + "x" * 39 + "E", "yz"], ["x" * 79 + "E", "yz"]),
            # The next text comes after something else than a color
            (["x" * 79 + "E", "\x1b[?25hABC"], ["x" * 79 + "E", "ABC"]),
            (["x" * 79 + "E", "\x1b(B\x1b[mABC"], ["x" * 79 + "E", "ABC"]),
            (["x" * 79 + "E", "\x1b=ABC"], ["x" * 79 + "E", "ABC"]),
            # At the edge of a row
            (["x" * 80 + "|\b", "/\b", "-\b", "+"], ["x" * 80, "+"]),
            (["x" * 79 + "E", "\t", "yz"], ["x" * 79 + "E", "yz"]),
            (["x" * 79 + "e", "\u0301", "yz"], ["x" * 79 + "\u00e9", "yz"]),
        ],
        ids=["reset", "reset in a full row", "cursor", "reset first", "keypad", "spinner", "tab", "accent"],
    )
    def test_it_is_as_on_a_terminal_without_a_toolbar(self, make_rows, pieces, expected) -> None:
        shown = self.shown_after(make_rows(1), pieces)
        assert [row.replace(" ", "") for row in shown] == expected

    def test_none_of_a_line_which_another_program_began_is_lost(self, make_rows) -> None:
        rows = make_rows(1)
        text = "abcdefghij" * 9
        contents = itertools.count()
        rows.app.main_session.bottom_toolbar = lambda: f"BAR {next(contents)}"
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            with rows.app.suspend_bottom_toolbar():
                rows.terminal.write("g" * 20)
            # Output does not wait until the terminal has said where that line ends, but this test is about what follows
            assert rows.app._command_toolbar._line_is_known.wait(5)
            for at in range(0, len(text), 10):
                rows.write(text[at : at + 10])
                rows.app._command_toolbar._call_in_ui(rows.app.reserved_toolbar.refresh)
            assert [row for row in rows.shown[:-1] if row] == ["g" * 20 + text[:60], text[60:]]

    def test_a_line_goes_on_where_it_was_when_the_window_gets_narrower(self, make_rows) -> None:
        """This terminal does not wrap it again, so the end of the line is not where the length of it says."""
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("x" * 120)
            rows.resize(24, 60)
            rows.write("NEXT")
            assert [row for row in rows.shown[:-1] if row] == ["x" * 60, "x" * 40 + "NEXT"]

    def test_a_line_which_began_in_a_window_too_short_for_the_toolbar_stays_whole(self, make_rows) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("x" * 80)
            rows.resize(2)
            rows.write("\nabc")
            rows.resize(24)
            assert rows.is_reserved(24)
            rows.write("def")
            assert "abcdef" in rows.shown

    def test_a_full_row_which_is_drawn_again_stays_on_its_row(self, make_rows) -> None:
        """What comes next starts with a carriage return, and does not need another row."""
        assert self.shown_after(make_rows(1), [f"\r{number:080}" for number in range(5)]) == [f"{4:080}"]

    def test_a_line_is_left_to_the_terminal_while_the_toolbar_stays_as_it_is(self, make_rows) -> None:
        """Nothing has moved the cursor, and a line which the terminal wraps itself can be copied as one."""
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            for text in ("x" * 80, "next"):
                written = len(rows.terminal.getvalue())
                rows.write(text)
                assert rows.terminal.getvalue()[written:] == text

    def test_a_resize_which_the_write_itself_notices_moves_the_cursor_too(self, make_rows) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("x" * 80)
            resize(rows.harness, rows.terminal, 23, 80)
            rows.write("next")
            assert [row for row in rows.shown[:-1] if row] == ["x" * 80, "next"]

    def test_the_toolbar_is_not_asked_for_with_each_of_many_writes(self, make_rows) -> None:
        """get_bottom_toolbar() can take a while, and would hold up a command which writes a lot."""
        rows = make_rows(1)
        ui = rows.app.main_session.app
        before = ui.min_redraw_interval
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                # It is longer by now if the first frame took long
                assert ui.min_redraw_interval >= command_toolbar._SHORTEST_REFRESH
            assert ui.min_redraw_interval == before

    @pytest.mark.parametrize(
        ("spent", "refresh_interval", "own", "expected"),
        [
            (0.0, 0, None, 0.02),
            (0.001, 0, None, 0.02),
            (0.03, 0, None, 0.3),
            # One call can take long, as the first which has something to import does
            (5.0, 0, None, 1.0),
            # The application says itself how often
            (0.03, 0.1, None, 0.1),
            (0.03, 0.001, None, 0.02),
            (0.03, 10, None, 0.3),
            (0.001, 0, 0.5, 0.5),
        ],
    )
    def test_a_slow_toolbar_is_asked_for_less_often(self, spent, refresh_interval, own, expected) -> None:
        """It takes the time from the command which it is drawn for."""
        assert command_toolbar._redraw_interval(spent, refresh_interval, own) == pytest.approx(expected)

    def test_the_time_which_the_toolbar_takes_is_measured(self, make_rows) -> None:
        rows = make_rows(1)
        ui = rows.app.main_session.app

        def slow() -> str:
            processor, clock = time.thread_time() + 0.02, time.perf_counter() + 0.02
            while time.thread_time() < processor or time.perf_counter() < clock:
                pass
            return "BAR 1"

        rows.app.main_session.bottom_toolbar = slow
        before = ui.min_redraw_interval
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                rows.write("output\n")
                assert wait_for(lambda: ui.min_redraw_interval >= 0.2)
            # Nor is it measured while a prompt is drawn
            assert rows.read_prompt() == "next"
            assert ui.min_redraw_interval == before

    def test_a_fast_toolbar_is_not_slow_where_the_processor_s_time_is_counted_in_large_steps(
        self, make_rows, monkeypatch
    ) -> None:
        """Windows counts it in steps of 1/64 second, and any frame can be the one in which it goes on by one."""
        rows = make_rows(1)
        steps = itertools.count()
        spent: list[float] = []

        def record(seconds: float, *_: Any) -> float:
            spent.append(seconds)
            return command_toolbar._SHORTEST_REFRESH

        monkeypatch.setattr(command_toolbar, "_redraw_interval", record)
        monkeypatch.setattr(command_toolbar.time, "thread_time", lambda: next(steps) / 64)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            for _ in range(5):
                seen = len(spent)
                rows.write("output\n")
                assert wait_for(lambda seen=seen: len(spent) > seen)
        # The first is what the display starts with
        assert min(spent[1:]) < 1 / 64

    def test_a_toolbar_which_prints_is_not_asked_for_again_because_of_that(self, make_rows) -> None:
        rows = make_rows(1)
        asked = []

        def prints() -> str:
            asked.append(1)
            rows.app.poutput("debug")
            return "BAR 1"

        rows.app.main_session.bottom_toolbar = prints
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("output\n")
            time.sleep(0.2)
            assert len(asked) <= 4

    def test_a_row_which_ends_when_it_is_full_is_followed_by_the_next(self, make_rows) -> None:
        assert self.shown_after(make_rows(1), ["x" * 80, "\n", "next"]) == ["x" * 80, "next"]

    def test_the_toolbar_is_drawn_while_a_full_row_stays_unfinished(self, make_rows) -> None:
        """As with a display which a command goes on drawing over: it may be a long time until there is more."""
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("x" * 80)
            rows.content = "LATER"
            rows.app._command_toolbar._call_in_ui(rows.app.reserved_toolbar.refresh)
            assert rows.band == ["LATER"]


@pytest.mark.parametrize("lines", COUNTS)
class TestWipedByACommand:
    """What a command writes can take the toolbar off the screen, or the region away."""

    @pytest.mark.parametrize(
        "pieces",
        [
            ["\x1b[2J\x1b[H"],
            ["\x1b[H\x1b[J"],
            ["\x1b[H\x1b[0J"],
            ["\x1bc"],
            ["\x1b[r"],
            ["\x1b[2", "J\x1b[H"],
            ["\x1b", "c"],
        ],
    )
    def test_the_toolbar_is_drawn_again_with_the_same_write(self, make_rows, lines, pieces) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            for piece in pieces:
                rows.write(piece)
            assert rows.is_reserved(24)
            rows.write("new content")
            assert rows.shown[0] == "new content"
            for number in range(30):
                rows.write(f"\nline {number}")
            assert rows.is_reserved(24)
            assert rows.shown[-lines - 1] == "line 29"

    @pytest.mark.parametrize("switch", ["\x1b[?1049h", "\x1b[?1049h\x1b[?1049l"], ids=["there", "and back"])
    def test_the_toolbar_is_on_the_screen_which_the_command_switches_to(self, make_rows, lines, switch) -> None:
        rows = make_rows(lines)
        rows.terminal.screen.models_alternate_screen = True
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write(switch)
            assert rows.is_reserved(24)

    def test_a_scroll_region_of_the_command_s_own_is_left_alone(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("\x1b[3;9rits own")
            rows.app._command_toolbar._call_in_ui(rows.app.reserved_toolbar.refresh)
            assert rows.terminal.screen.margins == pyte.screens.Margins(2, 8)
            rows.write("\x1b[r")
            assert rows.is_reserved(24)

    @pytest.mark.parametrize("reset", ["\x1b[r", "\x1b[;r", "\x1b[1;24r", "\x1b[0;24r", "\x1bc", "\x1b[!p\x1b[r"])
    def test_a_scroll_region_of_the_command_s_own_outlasts_an_erase(self, make_rows, lines, reset) -> None:
        """The toolbar is drawn again, and what the command goes on to write scrolls where it wants it to."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("\x1b[2J\x1b[HHEADER")
            rows.write("\x1b[3;9r\x1b[5;1H\x1b[J")
            assert rows.band == rows.names
            assert rows.terminal.screen.margins == pyte.screens.Margins(2, 8)
            for number in range(12):
                rows.write(f"\nline {number}")
            assert rows.shown[0] == "HEADER"
            assert rows.shown[2:9] == [f"line {number}" for number in range(5, 12)]
            assert rows.band == rows.names
            rows.write(reset)
            assert rows.is_reserved(24)

    def test_a_scroll_region_down_to_the_last_row_is_the_command_s_own_too(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("\x1b[10;24r\x1b[2J")
            assert rows.terminal.screen.margins == pyte.screens.Margins(9, 23)

    def test_a_resize_takes_the_place_of_a_scroll_region_of_the_command_s_own(self, make_rows, lines) -> None:
        """The terminal drops it. What the command writes next is not to be taken for being in it still."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert wait_for(lambda: rows.is_reserved(24))
            rows.write("\x1b[3;9r")
            assert rows.app.reserved_toolbar.display.terminal.command_has_margins is True
            rows.resize(28)
            assert rows.app.reserved_toolbar.display.terminal.command_has_margins is False
            assert rows.is_reserved(28)

    def test_a_scroll_region_which_the_command_leaves_does_not_outlast_it(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                assert wait_for(lambda: rows.is_reserved(24))
                rows.write("\x1b[3;9r\x1b[2J\x1b[H")
            assert rows.read_prompt() == "next"
            assert rows.is_reserved(24)

    def test_the_toolbar_is_not_drawn_in_the_middle_of_a_link(self, make_rows, lines) -> None:
        """The terminal would end the link there, and show the rest of its address as text."""
        rows = make_rows(lines)
        contents = itertools.count()
        rows.harness.app.main_session.bottom_toolbar = lambda: f"BAR {next(contents)}"
        pieces = ["see \x1b]8;;http://example.com/a", "b", "c\x1b", "\\link\x1b]8;;\x1b\\\n"]
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            for piece in pieces:
                rows.write(piece)
                rows.app._command_toolbar._call_in_ui(rows.app.reserved_toolbar.refresh)
            assert "".join(pieces) in rows.terminal.getvalue()


@pytest.mark.parametrize("lines", COUNTS)
class TestContent:
    """How many rows there are is the setting's to say. What the toolbar shows changes only what is on them."""

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            ("", ["", "", ""]),
            ("a", ["a", "", ""]),
            ("a\n", ["a", "", ""]),
            ("a\nb\nc", ["a", "b", "c"]),
            ("a\n\nc", ["a", "", "c"]),
            ("\nb", ["", "b", ""]),
            ("a\nb\nc\nd", ["a", "b", "c"]),
            ("a\nb\nc\n", ["a", "b", "c"]),
            # The terminal emulator keeps an accent with its letter as the one character they make
            ("広" * 41 + "\n" + "e\u0301" * 80, ["広" * 39 + " …", "\xe9" * 80, ""]),
        ],
    )
    def test_each_line_has_its_own_row(self, make_rows, lines, content, expected) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert rows.is_reserved(24)
            written = len(rows.terminal.getvalue())
            rows.content = content
            # On the display's thread, as cmd2 does it. One from here could be painted over by an earlier one from there.
            rows.app._command_toolbar._call_in_ui(rows.app.reserved_toolbar.refresh)
            band = expected[:lines]
            if any(content.split("\n")[lines:]) and not band[-1].endswith("…"):
                # There are more lines than rows, which is marked at the right of the last row
                band[-1] = band[-1].ljust(79) + "…"
            assert rows.band == band
            assert rows.terminal.screen.margins == pyte.screens.Margins(0, 24 - lines - 1)
            # The region was not so much as installed again
            assert not re.search(r"\x1b\[[0-9;]*r", rows.terminal.getvalue()[written:])

    def test_the_mode_which_draws_with_the_prompt_ignores_the_count(self, make_rows, lines) -> None:
        rows = make_rows(lines, mode="legacy")
        rows.content = "one\ntwo"
        seen = []
        ui = rows.app.main_session.app
        ui.after_render += lambda _app: seen.append(rows.shown[-3:])
        with rows.app._reserved_toolbar_context():
            assert rows.app.reserved_toolbar is None
            rows.read_prompt()
        assert ["", "one", "two"] in seen
        assert rows.terminal.screen.margins is None


class TestNoLines:
    @pytest.mark.parametrize("mode", list(ToolbarMode))
    def test_there_is_no_toolbar_at_all(self, mode) -> None:
        """In no mode is the callback called, a row reserved, or a command given a display.

        That includes the mode which refuses to start where it cannot reserve rows. It was asked
        to reserve none.
        """
        harness = ApplicationHarness(mode=mode, lines=0)
        try:
            app = harness.app
            # The harness gives the application a session of its own. This one is as Cmd makes it.
            app.main_session = PromptSession(input=harness.pipe, output=harness.backend, bottom_toolbar=None)
            with (
                mock.patch.object(app, "get_bottom_toolbar") as get_bottom_toolbar,
                app._reserved_toolbar_context(),
                app._command_toolbar_context(),
            ):
                assert app.reserved_toolbar is None
                assert app._command_toolbar is None
                app.poutput("out")
            assert not get_bottom_toolbar.called
            assert harness.written() == "out\n"
        finally:
            harness.close()


@pytest.mark.parametrize("lines", COUNTS)
class TestToolbarTakenAway:
    """An application can take its session's toolbar away, and give it back, while its command loop runs."""

    @staticmethod
    def highlighted(rows: Rows) -> set[bool]:
        """Whether the cells of the toolbar's rows are drawn as a bar."""
        screen = rows.terminal.screen
        return {screen.buffer[row][x].reverse for row in range(24 - rows.lines, 24) for x in range(screen.columns)}

    def test_at_the_prompt(self, make_rows, lines) -> None:
        """No bar is left where it was. The rows stay reserved, and show it again once it is back."""
        rows = make_rows(lines)
        session = rows.app.main_session
        with rows.app._reserved_toolbar_context():
            rows.read_prompt()
            assert (rows.band, self.highlighted(rows)) == (rows.names, {True})
            toolbar, session.bottom_toolbar = session.bottom_toolbar, None
            rows.read_prompt()
            assert (rows.band, self.highlighted(rows)) == ([""] * lines, {False})
            assert rows.terminal.screen.margins == pyte.screens.Margins(0, 24 - lines - 1)
            session.bottom_toolbar = toolbar
            rows.read_prompt()
            assert (rows.band, self.highlighted(rows)) == (rows.names, {True})

    def test_during_a_command(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            rows.read_prompt()
            with rows.app._command_toolbar_context():
                rows.app.main_session.bottom_toolbar = None
                rows.app._command_toolbar.app.invalidate()
                assert wait_for(lambda: self.highlighted(rows) == {False})
                assert rows.band == [""] * lines

    def test_a_callback_without_content_still_has_a_bar(self, make_rows, lines) -> None:
        """As it does where prompt-toolkit draws the toolbar."""
        rows = make_rows(lines)
        rows.content = None
        with rows.app._reserved_toolbar_context():
            rows.read_prompt()
            assert (rows.band, self.highlighted(rows)) == ([""] * lines, {True})


@pytest.mark.parametrize("lines", COUNTS)
class TestLostRegion:
    """The rows are taken again if the terminal gave them up without cmd2 hearing of it.

    On Windows, a window which is made shorter and put back between two looks at its size has lost them,
    and has the size it had. Output which resets the terminal does the same anywhere.
    """

    @staticmethod
    def lose(rows: Rows) -> None:
        rows.terminal.screen.set_margins()
        cursor = rows.terminal.screen.cursor.y
        for row in range(rows.terminal.screen.lines - rows.lines, rows.terminal.screen.lines):
            if row != cursor:
                rows.terminal.screen.buffer.pop(row, None)
        assert rows.band != rows.names

    def test_at_the_prompt(self, make_rows, lines) -> None:
        """The next one has them again, above it all of what the command between them wrote."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            self.lose(rows)
            with rows.app._command_toolbar_context():
                rows.write("".join(f"{number}\n" for number in range(40)))
            assert rows.read_prompt() == "next"
            assert rows.is_reserved(24)
            assert rows.band == rows.names
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row.isdigit()] == [str(n) for n in range(40)]

    def test_a_cleared_screen(self, make_rows, lines) -> None:
        """What a command clears the screen with clears the toolbar too, whatever the scroll region is."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            with rows.app._command_toolbar_context():
                rows.terminal.write("\x1b[2J\x1b[H")
                assert rows.band != rows.names
                rows.write("cleared\n")
            assert rows.read_prompt() == "next"
            assert rows.band == rows.names
            assert [row for row in rows.shown[:-lines] if row] == ["cleared", "TEST> next"]

    def test_the_toolbar_is_written_once_for_each_prompt(self, make_rows, lines) -> None:
        """What it shows has not changed, so nothing else writes it."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            written = len(rows.terminal.getvalue())
            with rows.app._command_toolbar_context():
                rows.write("one\n")
                assert not any(name in rows.terminal.getvalue()[written:] for name in rows.names)
            assert rows.read_prompt() == "next"
            assert [rows.terminal.getvalue()[written:].count(name) for name in rows.names] == [1] * lines

    def test_a_terminal_which_does_not_take_them_back_at_once(self, make_rows, monkeypatch, lines) -> None:
        """They are taken again once the prompt is drawn, and the prompt is read all the same."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            self.lose(rows)
            display = rows.app.reserved_toolbar.display
            renew, failures = display.renew_region, [OSError("not now")]

            def fail_once() -> None:
                if failures:
                    raise failures.pop()
                renew()

            monkeypatch.setattr(display, "renew_region", fail_once)
            assert rows.read_prompt() == "next"
            assert not failures
            assert rows.is_reserved(24)
            assert rows.band == rows.names

    @pytest.mark.parametrize("output", ["", "partial", "done\n"])
    def test_during_a_command(self, make_rows, lines, output) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                rows.write("".join(f"{number}\n" for number in range(40)) + output)
                self.lose(rows)
            assert rows.read_prompt() == "next"
            assert rows.is_reserved(24)
            assert rows.band == rows.names
            expected = [str(number) for number in range(40)] + output.split() + ["TEST> next"]
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row] == expected

    def test_output_which_went_on_in_them_is_kept(self, make_rows, lines) -> None:
        """It is above the toolbar when that is drawn again."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                self.lose(rows)
                rows.write("\n".join(str(number) for number in range(40)))
                assert rows.shown[-1] == "39"
            assert rows.read_prompt() == "next"
            assert rows.band == rows.names
            expected = [*(str(number) for number in range(40)), "TEST> next"]
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row] == expected


@pytest.mark.parametrize("lines", COUNTS)
class TestResizedBeforeAPrompt:
    """The display of the command has stopped, and that of the prompt has not started: nothing else looks at the size.

    A hook which runs as a command ends writes then, and so does a command which has no display.
    """

    @pytest.mark.parametrize(("height", "width"), [(30, 80), (16, 80), (24, 60), (30, 60), (16, 100)])
    @pytest.mark.parametrize("output", ["", "partial", "done\n"])
    def test_nothing_is_written_over(self, make_rows, lines, height, width, output) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            with rows.app._command_toolbar_context():
                rows.write("".join(f"{number}\n" for number in range(30)))
                rows.write(output)
            resize(rows.harness, rows.terminal, height, width)
            if output != "partial":
                rows.terminal.write("".join(f"hook {number}\n" for number in range(8)))
            assert rows.read_prompt() == "next"
            assert rows.is_reserved(height)
            assert rows.band == rows.names
            hook = [] if output == "partial" else [f"hook {number}" for number in range(8)]
            expected = ["TEST> next", *(str(number) for number in range(30)), *output.split(), *hook, "TEST> next"]
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row and "BAR" not in row] == expected

    def test_a_terminal_which_became_too_short(self, make_rows, lines) -> None:
        """The prompt has all of it, and what was written is kept. Once it is taller again there is a toolbar."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                rows.write("one\n")
            resize(rows.harness, rows.terminal, lines + 1, 80)
            assert rows.read_prompt() == "next"
            assert rows.terminal.screen.margins is None
            resize(rows.harness, rows.terminal, 24, 80)
            assert rows.read_prompt() == "next"
            assert rows.is_reserved(24)
            assert [row for row in rows.scrolled_off + rows.shown[:-lines] if row and "BAR" not in row] == [
                "one",
                "TEST> next",
                "TEST> next",
            ]


@pytest.mark.parametrize("lines", COUNTS)
def test_the_toolbar_has_no_colors_once_there_are_to_be_none(make_rows, monkeypatch, lines) -> None:
    """The text is the same, so all which can have it drawn again is the setting."""
    monkeypatch.setattr(ru, "ALLOW_STYLE", ru.AllowStyle.ALWAYS)
    rows = make_rows(lines)
    rows.content = [("fg:ansired", rows.content)]
    screen = rows.terminal.screen

    def colors() -> set[str]:
        return {screen.buffer[row][column].fg for row in range(24 - lines, 24) for column in range(5)}

    with rows.app._reserved_toolbar_context():
        assert rows.read_prompt() == "next"
        assert colors() == {"red"}
        rows.app.allow_style = ru.AllowStyle.NEVER
        assert rows.read_prompt() == "next"
        assert colors() == {"default"}
        assert rows.band == rows.names
        rows.app.allow_style = ru.AllowStyle.ALWAYS
        assert rows.read_prompt() == "next"
        assert colors() == {"red"}
