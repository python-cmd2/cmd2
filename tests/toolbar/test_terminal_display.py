"""Tests for geometry snapshots, backend capability and reservation ownership.

Where a test guards against a particular defect, its docstring says which change to the code it
has to catch -- a test that passes both with and without the defect it is named for is worse than
no test, because it reports coverage that is not there.
"""

import io
import re
from types import SimpleNamespace
from unittest import mock

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from cmd2.toolbar.reserved_output import ReservedOutput
from cmd2.toolbar.terminal_display import Geometry, PhysicalTerminal, TerminalDisplay

from .support import Screen, make_output


class HomegrownOutput:
    """An output cmd2 has never qualified. Capability must not guess in its favour."""


def make_resizable_output(rows: int = 24, columns: int = 80) -> tuple[Vt100_Output, io.StringIO, Screen]:
    """Build a real Vt100_Output whose size can be changed later."""
    stream = io.StringIO()
    screen = Screen(rows, columns)
    return Vt100_Output(stream, screen.size), stream, screen


class TestGeometry:
    def test_shutdown_clears_a_bar_retained_for_an_unfinished_pager(self) -> None:
        output, stream = make_output()
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff(defer_band_clear=True)
        stream.seek(0)
        stream.truncate()
        display.release()
        assert "\x1b[24;1H\x1b[0m\x1b[J" in stream.getvalue()
        assert display._deferred_band is None

    def test_usable_rows_subtracts_the_reservation_exactly_once(self) -> None:
        """The double-subtraction mutation: at 24 rows with 1 reserved, 22 is the wrong answer."""
        geometry = Geometry(generation=1, physical_rows=24, columns=80, reserved_rows=1)
        assert geometry.usable_rows == 23

    def test_virtual_size_is_one_reservation_shorter_than_physical(self) -> None:
        geometry = Geometry(generation=1, physical_rows=24, columns=80, reserved_rows=1)
        assert geometry.physical_size == Size(rows=24, columns=80)
        assert geometry.virtual_size == Size(rows=23, columns=80)

    def test_width_is_carried_through_unchanged(self) -> None:
        """Reserving rows must not narrow the terminal."""
        geometry = Geometry(generation=1, physical_rows=24, columns=132, reserved_rows=2)
        assert geometry.virtual_size.columns == 132

    def test_multiple_reserved_rows_are_all_withheld(self) -> None:
        assert Geometry(generation=1, physical_rows=24, columns=80, reserved_rows=3).usable_rows == 21

    def test_a_snapshot_cannot_be_mutated(self) -> None:
        """Geometry is a generation, not a variable: changes make a new snapshot."""
        geometry = Geometry(generation=1, physical_rows=24, columns=80, reserved_rows=1)
        with pytest.raises(AttributeError):
            geometry.physical_rows = 30  # type: ignore[misc]

    @pytest.mark.parametrize(("rows", "reserved"), [(3, 1), (4, 2), (24, 1), (24, 22)])
    def test_eligible_when_at_least_two_usable_rows_remain(self, rows: int, reserved: int) -> None:
        assert Geometry(generation=1, physical_rows=rows, columns=80, reserved_rows=reserved).is_eligible

    @pytest.mark.parametrize(("rows", "reserved"), [(2, 1), (1, 1), (3, 2), (24, 23), (24, 24), (24, 0)])
    def test_ineligible_below_the_two_usable_row_floor(self, rows: int, reserved: int) -> None:
        """One usable row is not a narrower region; the terminal ignores it outright."""
        assert not Geometry(generation=1, physical_rows=rows, columns=80, reserved_rows=reserved).is_eligible


class TestBackendCapability:
    """Capability comes from backend identity, never from shell name, TERM, or isinstance."""

    def test_vt100_backend_is_qualified(self) -> None:
        output, _ = make_output()
        assert PhysicalTerminal(output).supports_reservation

    def test_dummy_output_is_not_a_terminal(self) -> None:
        terminal = PhysicalTerminal(DummyOutput())
        supported, reason = terminal.capability()
        assert not supported
        assert "not a terminal" in reason

    def test_an_unknown_backend_gets_compatibility_rendering(self) -> None:
        """A wrong guess corrupts the screen, so an unrecognized backend is never assumed good."""

        supported, reason = PhysicalTerminal(HomegrownOutput()).capability()
        assert not supported
        assert "not a qualified backend" in reason

    def test_isinstance_of_output_is_not_enough_on_its_own(self) -> None:
        """Windows10_Output satisfies isinstance without inheriting the interface, and legacy
        Win32Output satisfies it while having no VT scroll margins at all. A capability check
        that accepted every Output would inject DECSTBM into a console that cannot honour it.
        """
        from prompt_toolkit.output import Output

        homegrown = DummyOutput()
        assert isinstance(homegrown, Output)
        assert not PhysicalTerminal(homegrown).supports_reservation

    def test_the_physical_layer_refuses_to_wrap_the_adapter(self) -> None:
        """Sizing from the adapter would subtract the reservation a second time."""
        output, _ = make_output()
        display = TerminalDisplay(output)
        display.acquire()
        with pytest.raises(TypeError, match="not the reserved adapter"):
            PhysicalTerminal(display.output)


class TestPhysicalGeometry:
    def test_size_comes_from_the_unwrapped_backend(self) -> None:
        output, _ = make_output(rows=40, cols=100)
        assert PhysicalTerminal(output).physical_size() == Size(rows=40, columns=100)

    def test_measure_stamps_the_generation_and_reservation(self) -> None:
        output, _ = make_output(rows=24)
        geometry = PhysicalTerminal(output).measure(generation=7, reserved_rows=2)
        assert (geometry.generation, geometry.physical_rows, geometry.reserved_rows) == (7, 24, 2)
        assert geometry.usable_rows == 22

    def test_buffer_id_is_none_where_the_backend_has_no_viewport_notion(self) -> None:
        output, _ = make_output()
        assert PhysicalTerminal(output).buffer_id() is None


class TestAcquisition:
    def test_acquiring_installs_the_region_and_flushes_it(self) -> None:
        """A region merely buffered is a reservation only promised."""
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        assert display.acquire()
        assert stream.getvalue() == "\x1bD\x1b[1A\x1b7\x1b[1;23r\x1b8"
        assert not output._buffer

    def test_releasing_restores_full_screen_margins_immediately(self) -> None:
        """Margins left installed would trap every later line of shell output inside them."""
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        stream.truncate(0), stream.seek(0)
        display.release()
        assert stream.getvalue() == "\x1b7\x1b[24;1H\x1b[0m\x1b[J\x1b[r\x1b8"
        assert not output._buffer

    def test_the_region_is_reset_when_the_body_raises(self) -> None:
        output, stream = make_output(rows=24)

        def blow_up() -> None:
            stream.truncate(0), stream.seek(0)
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"), TerminalDisplay(output):
            blow_up()
        assert stream.getvalue() == "\x1b7\x1b[24;1H\x1b[0m\x1b[J\x1b[r\x1b8"

    def test_release_is_idempotent(self) -> None:
        """Cleanup paths call this freely; a second reset would move the cursor again."""
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        display.release()
        stream.truncate(0), stream.seek(0)
        display.release()
        display.release()
        assert stream.getvalue() == ""

    def test_nested_leases_share_one_region(self) -> None:
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        with display:
            stream.truncate(0), stream.seek(0)
            with display:
                assert display.lease_depth == 2
            assert stream.getvalue() == "", "the inner release tore down a shared reservation"
            assert display.is_reserved
        assert not display.is_reserved

    def test_an_unqualified_backend_is_left_alone(self) -> None:
        """Compatibility rendering means no sequences at all, not a narrower region."""
        display = TerminalDisplay(DummyOutput())
        assert not display.acquire()
        assert not display.is_reserved
        assert display.output is display.terminal.output

    def test_a_fresh_size_is_read_at_every_activation(self) -> None:
        """Geometry frozen at construction is wrong the moment the window is resized."""
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        assert display.geometry is not None
        assert display.geometry.usable_rows == 23
        display.release()

        screen.rows = 40
        stream.truncate(0), stream.seek(0)
        display.acquire()
        assert stream.getvalue() == "\x1bD\x1b[1A\x1b7\x1b[1;39r\x1b8"
        assert display.geometry is not None
        assert display.geometry.usable_rows == 39

    def test_each_activation_is_a_new_generation(self) -> None:
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        assert display.geometry is not None
        first = display.geometry.generation
        display.release()
        display.acquire()
        assert display.geometry is not None
        assert display.geometry.generation > first

    def test_reserved_rows_must_be_at_least_one(self) -> None:
        output, _ = make_output()
        with pytest.raises(ValueError, match="at least 1"):
            TerminalDisplay(output, reserved_rows=0)


@pytest.mark.parametrize("reserved", [1, 2, 3])
class TestRenewal:
    def test_the_region_is_installed_again(self, reserved: int) -> None:
        output, stream, _screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output, reserved_rows=reserved)
        display.acquire()
        geometry = display.geometry
        stream.truncate(0), stream.seek(0)
        display.renew_region()
        written = stream.getvalue()
        assert written.index("\x1b[r") < written.index("\x1bD") < written.index(f"\x1b[1;{24 - reserved}r")
        assert "\x1b[J" not in written, "what the toolbar shows is to stay until it is drawn again"
        assert display.geometry is geometry

    def test_a_region_which_is_not_installed_is_not(self, reserved: int) -> None:
        output, stream, _screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output, reserved_rows=reserved)
        display.renew_region()
        display.acquire()
        display.release_region_for_handoff()
        stream.truncate(0), stream.seek(0)
        display.renew_region()
        assert stream.getvalue() == ""


@pytest.mark.parametrize("reserved", [1, 2, 3])
class TestTwoRowFloor:
    """The named regression ``test_one_usable_row_releases_reservation``."""

    def test_one_usable_row_never_installs_a_degenerate_region(self, reserved: int) -> None:
        """A terminal ignores ``1;1r`` and then scrolls straight through the reserved row.

        The failure is total, not degraded, so the only correct response is to release. This
        must catch a mutation that clamps the region to one row instead of refusing it.
        """
        output, stream = make_output(rows=reserved + 1)
        display = TerminalDisplay(output, reserved_rows=reserved)
        assert not display.acquire()
        assert not display.is_reserved
        assert "\x1b[1;1r" not in stream.getvalue()
        assert stream.getvalue() == ""

    def test_full_geometry_and_the_plain_backend_are_used_while_released(self, reserved: int) -> None:
        output, _ = make_output(rows=reserved + 1)
        display = TerminalDisplay(output, reserved_rows=reserved)
        display.acquire()
        assert display.geometry is None
        assert display.output.get_size() == Size(rows=reserved + 1, columns=80)
        assert not isinstance(display.output, ReservedOutput)

    def test_shrinking_below_the_floor_releases_an_installed_region(self, reserved: int) -> None:
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output, reserved_rows=reserved)
        display.acquire()
        assert display.is_reserved

        screen.rows = reserved + 1
        stream.truncate(0), stream.seek(0)
        assert not display.reconfigure()
        assert not display.is_reserved
        written = stream.getvalue()
        assert written.startswith("\x1b7\x1b[r\x1b8"), "margins must be restored first, and not narrowed"
        assert not re.search(r"\x1b\[[0-9;]+r", written)

    def test_a_region_which_could_not_be_released_is_released_later(self, reserved: int, monkeypatch) -> None:
        """Forgotten, it would confine what a terminal which keeps its margins shows from then on."""
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output, reserved_rows=reserved)
        display.acquire()

        screen.rows = reserved + 1
        stream.truncate(0), stream.seek(0)
        with monkeypatch.context() as patched:
            patched.setattr(display.terminal, "release_region", lambda: 1 / 0)
            with pytest.raises(ZeroDivisionError):
                display.reconfigure()
        assert "\x1b[r" not in stream.getvalue()
        assert not display.reconfigure()
        assert "\x1b[r" in stream.getvalue()

    def test_growing_back_above_the_floor_reacquires(self, reserved: int) -> None:
        output, _stream, screen = make_resizable_output(rows=reserved + 1, columns=80)
        display = TerminalDisplay(output, reserved_rows=reserved)
        display.acquire()
        assert not display.is_reserved

        screen.rows = reserved + 2
        assert display.reconfigure()
        assert display.is_reserved
        assert display.geometry is not None
        assert display.geometry.usable_rows == 2

    def test_reconfigure_does_nothing_without_a_lease(self, reserved: int) -> None:
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output, reserved_rows=reserved)
        assert not display.reconfigure()
        assert stream.getvalue() == ""


def test_a_resize_erases_the_old_band_when_output_has_moved_on_to_its_row() -> None:
    """A terminal drops the scroll region when it is resized, and the next line to end moves on to the band.

    The cursor is then at the start of the old band's row. Kept as the row output goes on from,
    the next line would be written over the old toolbar and leave the rest of it in the output.
    """
    import pyte

    output, stream, size = make_resizable_output(rows=24, columns=80)
    display = TerminalDisplay(output)
    display.acquire()
    size.rows = 32
    stream.truncate(0), stream.seek(0)
    assert display.reconfigure(cursor_row_is_fresh=True)

    # Eight rows came back from the scrollback, and a line was written before the news of it.
    screen = pyte.Screen(80, 32)
    terminal = pyte.Stream(screen)
    for number, text in enumerate([*SCROLLBACK, *OUTPUT, BAND], 1):
        terminal.feed(f"\x1b[{number};1H{text}")
    terminal.feed("\x1b[32;1H")
    terminal.feed(stream.getvalue())
    terminal.feed("next line")

    # Making room took the top row, and the band's row is where output goes on.
    shown = [line.rstrip() for line in screen.display]
    assert shown == [*SCROLLBACK[1:], *OUTPUT, "next line", ""]
    assert screen.margins == pyte.screens.Margins(0, 30)


def test_erasing_a_fresh_row_does_not_start_in_the_corner() -> None:
    """iTerm2 would save the screen, and the old band with it, to its scrollback."""
    output, stream = make_output()
    PhysicalTerminal(output).erase_below_cursor(cursor_row_is_fresh=True)
    assert "\x1b[J" in stream.getvalue()
    assert stream.getvalue() == "\x1b7\x1b[0m\x1b[K\x1b[C\x1b[J\x1b8"


@pytest.mark.parametrize("fresh", [False, True])
def test_rows_are_not_cleared_in_the_colors_of_a_command(fresh: bool) -> None:
    """A terminal clears in the background color it was last told, which a command can have left on."""
    import pyte

    output, stream = make_output()
    PhysicalTerminal(output).erase_below_cursor(cursor_row_is_fresh=fresh)

    screen = pyte.Screen(80, 24)
    terminal = pyte.Stream(screen)
    terminal.feed(f"\x1b[23;1H{BAND}\x1b[24;1H{BAND}")
    terminal.feed("\x1b[23;1H" if fresh else "\x1b[22;1Houtput")
    terminal.feed("\x1b[1;37;44m")
    terminal.feed(stream.getvalue())
    terminal.feed(" goes on")

    row, text = (22, " goes on") if fresh else (21, "output goes on")
    assert [line.rstrip() for line in screen.display[21:]] == [text if number == row else "" for number in (21, 22, 23)]
    written = [screen.buffer[row][column] for column in range(len(text) - len(" goes on"), len(text))]
    assert {(cell.fg, cell.bg, cell.bold) for cell in written} == {("white", "blue", True)}, "the command's colors were lost"
    cleared = [
        screen.buffer[number][column]
        for number in (21, 22, 23)
        for column in range(80)
        if (number, column) >= (row, len(text))
    ]
    assert {cell.bg for cell in cleared} == {"default"}


#: A screen of 24 rows which command output has filled, and the toolbar on its last row.
OUTPUT = [f"line {number:02d}" for number in range(23)]
BAND = "TOOLBAR n=75".ljust(80, ".")
#: Rows which had scrolled off the top, and which some terminals bring back when they grow.
SCROLLBACK = [f"earlier {number}" for number in range(8)]


class TestResize:
    def test_reconfigure_installs_the_region_for_the_new_height(self) -> None:
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()

        screen.rows = 40
        stream.truncate(0), stream.seek(0)
        assert display.reconfigure()
        # A resize starts from full-screen margins, makes room for the new band, erases what
        # is below the cursor's row -- the old band's stale toolbar, wherever the terminal has
        # put it -- and installs the new region.
        assert stream.getvalue() == "\x1b7\x1b[r\x1b8\x1bD\x1b[1A\x1b7\x1b[0m\x1b[B\r\x1b[J\x1b8\x1b7\x1b[1;39r\x1b8"

    @pytest.mark.parametrize(
        ("moved", "rows", "columns", "before", "cursor_row"),
        [
            # Rows were added at the bottom: output and the old band are where they were.
            pytest.param("nothing", 32, 80, [*OUTPUT, BAND], 23, id="rows added at the bottom"),
            # Rows came back from the scrollback at the top: everything moved down with them,
            # and the row the old band was on now holds a line of output.
            pytest.param("down", 32, 80, [*SCROLLBACK, *OUTPUT, BAND], 31, id="rows brought back from the scrollback"),
            # The window was made narrower and its rows rewrapped: the old band, which filled
            # its row, is two rows now, and a row of output has gone to the scrollback for it.
            pytest.param("up", 24, 60, [*OUTPUT[1:], BAND[:60], BAND[60:]], 22, id="rows rewrapped"),
            # Rows were taken from the top: the old band is still the last row.
            pytest.param("up", 16, 80, [*OUTPUT[8:], BAND], 15, id="rows taken from the top"),
        ],
    )
    def test_a_resize_erases_the_old_band_wherever_the_terminal_put_it(self, moved, rows, columns, before, cursor_row) -> None:
        """And erases nothing else: where the old band's rows are afterwards is up to the terminal."""
        import pyte

        output, stream, size = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        size.rows, size.columns = rows, columns
        stream.truncate(0), stream.seek(0)
        assert display.reconfigure()

        # The screen as the terminal left it, with the cursor after the last line of output.
        screen = pyte.Screen(columns, rows)
        terminal = pyte.Stream(screen)
        for number, text in enumerate(before, 1):
            terminal.feed(f"\x1b[{number};1H{text}")
        terminal.feed(f"\x1b[{cursor_row};8H")
        terminal.feed(stream.getvalue())

        output_rows = [text for text in before if not text.startswith("TOOLBAR") and text.strip(".")]
        shown = [line.rstrip() for line in screen.display]
        assert shown == output_rows + [""] * (rows - len(output_rows)), moved
        assert (screen.cursor.y + 1, screen.cursor.x + 1) == (cursor_row, 8)
        assert screen.margins == pyte.screens.Margins(0, rows - 2)

    def test_a_width_change_alone_is_still_a_new_generation(self) -> None:
        """Toolbar height is measured against the width, so a rewrap can change the reservation."""
        output, _stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        assert display.geometry is not None
        before = display.geometry.generation

        screen.columns = 40
        display.reconfigure()
        assert display.geometry is not None
        assert display.geometry.columns == 40
        assert display.geometry.generation > before


class TestReleaseWhichTheTerminalDoesNotTake:
    def test_it_is_sent_again_until_it_is_taken(self, monkeypatch) -> None:
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        stream.truncate(0), stream.seek(0)
        with monkeypatch.context() as patched:
            patched.setattr(stream, "write", mock.Mock(side_effect=BlockingIOError("try again")))
            with pytest.raises(BlockingIOError):
                display.release()
            assert not display.is_reserved
            with pytest.raises(BlockingIOError):
                display.finish_release()
        display.finish_release()
        display.finish_release()
        assert stream.getvalue() == "\x1b7\x1b[24;1H\x1b[0m\x1b[J\x1b[r\x1b8"


class TestScreenBufferHandoff:
    def test_entering_the_alternate_screen_restores_full_margins(self) -> None:
        """The program taking over knows nothing about a reservation."""
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        stream.truncate(0), stream.seek(0)
        display.release_region_for_handoff()
        assert stream.getvalue() == "\x1b7\x1b[24;1H\x1b[0m\x1b[J\x1b[r\x1b8"
        assert not display.is_reserved

    def test_the_lease_survives_a_handoff(self) -> None:
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff()
        assert display.lease_depth == 1

    def test_returning_measures_afresh_rather_than_restoring_the_old_snapshot(self) -> None:
        """A program that resized the window in between would otherwise pin the toolbar
        to a row that is no longer the bottom one."""
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff()

        screen.rows = 40
        stream.truncate(0), stream.seek(0)
        display.reacquire_region_after_handoff()
        assert stream.getvalue() == "\x1bD\x1b[1A\x1b7\x1b[1;39r\x1b8"
        assert display.geometry is not None
        assert display.geometry.usable_rows == 39

    def test_returning_to_a_terminal_below_the_floor_stays_released(self) -> None:
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff()

        screen.rows = 2
        stream.truncate(0), stream.seek(0)
        display.reacquire_region_after_handoff()
        assert not display.is_reserved
        assert stream.getvalue() == ""

    def test_a_handoff_return_without_a_handoff_does_nothing(self) -> None:
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        stream.truncate(0), stream.seek(0)
        display.reacquire_region_after_handoff()
        assert stream.getvalue() == ""


class TestFailedAcquisition:
    def test_a_failed_install_leaves_full_screen_margins_behind(self) -> None:
        """A half-installed region is worse than none: the shell would inherit it."""
        output, _stream = make_output(rows=24)

        def explode(_sequence: str) -> None:
            raise OSError("write failed")

        display = TerminalDisplay(output)
        display.terminal.write_margin_change = explode  # type: ignore[method-assign]
        with pytest.raises(OSError, match="write failed"):
            display.acquire()

        display.terminal.write_margin_change = PhysicalTerminal(output).write_margin_change  # type: ignore[method-assign]
        assert not display.is_reserved

    def test_a_failed_install_does_not_leave_a_lease_held(self) -> None:
        """A lease left behind would make the next release a no-op and strand the margins."""
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)
        calls: list[str] = []

        def explode(_sequence: str) -> None:
            calls.append("attempted")
            if len(calls) == 1:
                raise OSError("write failed")

        display.terminal.write_margin_change = explode  # type: ignore[method-assign]
        with pytest.raises(OSError, match="write failed"):
            display.acquire()
        assert display.lease_depth == 0
        assert calls == ["attempted", "attempted"], "the region reset was not attempted"


class NativeRowsOutput:
    """A Windows-like output that reports rows below the cursor from the console API."""

    def __init__(self, rows: int, rows_below: int) -> None:
        self._rows = rows
        self._rows_below = rows_below

    def get_size(self) -> Size:
        return Size(rows=self._rows, columns=80)

    def get_rows_below_cursor_position(self) -> int:
        return self._rows_below


class TestCursorRow:
    def test_a_vt_backend_cannot_report_the_cursor_directly(self) -> None:
        output, _ = make_output()
        assert PhysicalTerminal(output).cursor_row() is None

    def test_a_vt_backend_cannot_report_the_column_either(self) -> None:
        output, _ = make_output()
        assert PhysicalTerminal(output).cursor_column() is None

    def test_the_width_at_which_a_line_goes_on_in_the_next_row(self) -> None:
        """A Windows console says so itself. prompt-toolkit's size of it leaves out the last column."""
        console = WindowsLikeScreen()
        console.columns = 91
        geometry = PhysicalTerminal(console).measure(generation=1, reserved_rows=1)  # type: ignore[arg-type]
        assert (geometry.columns, geometry.row_columns) == (91, 92)
        output, _ = make_output(rows=24, cols=80)
        geometry = PhysicalTerminal(output).measure(generation=1, reserved_rows=1)
        assert (geometry.columns, geometry.row_columns) == (80, 80)

    def test_a_windows_console_reports_the_column(self) -> None:
        assert PhysicalTerminal(WindowsLikeScreen()).cursor_column() == 7  # type: ignore[arg-type]

    def test_the_row_is_one_based_from_the_top_of_the_viewport(self) -> None:
        """Windows says how many rows are below the cursor, the last row included."""
        output = NativeRowsOutput(rows=21, rows_below=5)
        assert PhysicalTerminal(output).cursor_row() == 17  # type: ignore[arg-type]

    def test_the_bottom_row_has_one_row_below_it(self) -> None:
        output = NativeRowsOutput(rows=21, rows_below=1)
        assert PhysicalTerminal(output).cursor_row() == 21  # type: ignore[arg-type]


class WindowsLikeScreen:
    """A Windows output whose viewport origin can be moved between reads."""

    class _Window:
        def __init__(self, top: int) -> None:
            self.Left = 0
            self.Top = top

    class _Size:
        X = 92
        Y = 21

    class _Info:
        def __init__(self, top: int) -> None:
            self.srWindow = WindowsLikeScreen._Window(top)
            self.dwSize = WindowsLikeScreen._Size()
            self.dwCursorPosition = SimpleNamespace(X=6, Y=top)

    def __init__(self) -> None:
        self.top = 0
        self.rows = 21
        self.columns = 92
        self.written: list[str] = []

    def get_win32_screen_buffer_info(self) -> "WindowsLikeScreen._Info":
        return WindowsLikeScreen._Info(self.top)

    def get_size(self) -> Size:
        return Size(rows=self.rows, columns=self.columns)

    def write_raw(self, data: str) -> None:
        self.written.append(data)

    def flush(self) -> None:
        pass


@pytest.fixture
def qualified_windows_double(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat the Windows test double as a qualified backend.

    Capability is decided by exact class identity, which is what keeps an unrecognized
    backend from having DECSTBM injected into it. These tests are about viewport-origin
    invalidation rather than capability, so the double is qualified explicitly rather than
    by loosening the rule under test elsewhere.
    """
    import cmd2.toolbar.terminal_display as td

    name = f"{WindowsLikeScreen.__module__}.{WindowsLikeScreen.__qualname__}"
    monkeypatch.setattr(td, "_QUALIFIED_BACKENDS", td._QUALIFIED_BACKENDS | {name})


@pytest.mark.usefixtures("qualified_windows_double")
class TestViewportOrigin:
    def test_buffer_id_records_the_viewport_origin_and_buffer_size(self) -> None:
        screen = WindowsLikeScreen()
        assert PhysicalTerminal(screen).buffer_id() == (0, 0, 92, 21)  # type: ignore[arg-type]

    def test_a_moved_viewport_invalidates_the_generation(self) -> None:
        """Absolute row numbers address different cells after the viewport moves, even
        though width and height are unchanged."""
        screen = WindowsLikeScreen()
        display = TerminalDisplay(screen)  # type: ignore[arg-type]
        display._depth = 1
        display._geometry = display._measure()
        before = display.geometry.generation  # type: ignore[union-attr]

        screen.top = 5
        assert display.revalidate_viewport()
        assert display.geometry is not None
        assert display.geometry.generation > before
        assert display.geometry.buffer_id == (0, 5, 92, 21)

    def test_an_unmoved_viewport_rebuilds_nothing(self) -> None:
        screen = WindowsLikeScreen()
        display = TerminalDisplay(screen)  # type: ignore[arg-type]
        display._depth = 1
        display._geometry = display._measure()
        before = display.geometry.generation  # type: ignore[union-attr]

        assert display.revalidate_viewport()
        assert display.geometry is not None
        assert display.geometry.generation == before

    def test_revalidating_while_released_reports_no_reservation(self) -> None:
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)
        assert not display.revalidate_viewport()


class ClassicConsole(WindowsLikeScreen):
    """A console which draws below what its window shows, as conhost can after its window was resized."""

    def __init__(self, below: int) -> None:
        super().__init__()
        #: How many rows of the buffer further down than the window escape sequences are drawn
        self.below = below
        self.cursor = SimpleNamespace(X=4, Y=12)
        self.unflushed = False
        self.out_of_view: list[str] = []
        self.win32_output = self

    def get_win32_screen_buffer_info(self) -> "WindowsLikeScreen._Info":
        info = super().get_win32_screen_buffer_info()
        info.dwCursorPosition = self.cursor  # type: ignore[attr-defined]
        return info

    def cursor_goto(self, row: int = 0, column: int = 0) -> None:
        """Move the cursor, which has conhost show the part of its buffer it draws in."""
        assert not self.unflushed, "the cursor was moved before what was written had reached the console"
        assert (column, row) == (self.cursor.X, self.cursor.Y), "the cursor did not stay where it was"
        self.top += self.below
        self.below = 0

    def write_raw(self, data: str) -> None:
        super().write_raw(data)
        self.unflushed = True
        if self.below:
            self.out_of_view.append(data)

    def flush(self) -> None:
        self.unflushed = False


class TestClassicConsoleWindow:
    """The rows are only reserved where the window shows them.

    A classic Windows console keeps the part of its buffer which escape sequences are drawn in apart
    from the part which its window shows, and a resize can leave the first below the second.
    """

    @pytest.fixture(autouse=True)
    def _qualified(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(PhysicalTerminal, "supports_reservation", True)

    def test_when_the_rows_are_first_reserved(self) -> None:
        console = ClassicConsole(below=8)
        display = TerminalDisplay(console)  # type: ignore[arg-type]
        assert display.acquire()
        assert console.written
        assert not console.out_of_view
        assert display.geometry is not None
        assert display.geometry.buffer_id == (0, 8, 92, 21), "the window was looked at before it was moved"

    def test_when_the_window_is_resized(self) -> None:
        console = ClassicConsole(below=0)
        display = TerminalDisplay(console)  # type: ignore[arg-type]
        assert display.acquire()

        console.rows, console.below = 15, 8
        assert display.reconfigure()
        assert not console.out_of_view
        assert display.geometry is not None
        assert display.geometry.buffer_id == (0, 8, 92, 21), "the window was looked at before it was moved"

    def test_when_the_rows_are_taken_again_for_a_prompt(self) -> None:
        """The window can be made shorter and put back between two looks at its size."""
        console = ClassicConsole(below=0)
        display = TerminalDisplay(console)  # type: ignore[arg-type]
        assert display.acquire()

        console.below = 8
        display.renew_region()
        assert not console.out_of_view

    def test_what_is_waiting_to_be_written_goes_first(self) -> None:
        """It can move the cursor, which would then be put back."""
        console = ClassicConsole(below=0)
        display = TerminalDisplay(console)  # type: ignore[arg-type]
        assert display.acquire()

        console.write_raw("not flushed yet")
        display.renew_region()
        assert not console.unflushed


class TestReleasedStateIsInert:
    def test_a_handoff_release_without_a_reservation_does_nothing(self) -> None:
        output, stream = make_output(rows=2)
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff()
        assert stream.getvalue() == ""

    def test_releasing_an_unreserved_lease_emits_nothing(self) -> None:
        """Below the floor there is no region to reset, and an unpaired reset moves the cursor."""
        output, stream = make_output(rows=2)
        display = TerminalDisplay(output)
        display.acquire()
        display.release()
        assert stream.getvalue() == ""


class TestHandoffSuspendsReconfiguration:
    """A handoff keeps the lease deliberately, so lease depth alone does not mean the
    terminal is ours to write margins to."""

    def test_reconfigure_is_inert_while_a_guest_owns_the_terminal(self) -> None:
        """Reinstalling margins here would restrict the screen of the program that has it."""
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff()
        stream.truncate(0), stream.seek(0)

        assert not display.reconfigure()
        assert stream.getvalue() == ""
        assert not display.is_reserved

    def test_a_resize_during_a_handoff_is_applied_when_the_terminal_comes_back(self) -> None:
        """The suppressed reconfigure loses nothing: the return path measures afresh."""
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff()

        screen.rows = 40
        display.reconfigure()
        stream.truncate(0), stream.seek(0)
        display.reacquire_region_after_handoff()

        assert stream.getvalue() == "\x1bD\x1b[1A\x1b7\x1b[1;39r\x1b8"
        assert display.geometry is not None
        assert display.geometry.usable_rows == 39

    def test_an_ineligible_return_unbinds_the_adapter(self) -> None:
        """Otherwise callers keep getting a virtual view of a terminal with no reservation."""
        output, _stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        assert isinstance(display.output, ReservedOutput)
        display.release_region_for_handoff()

        screen.rows = 2
        display.reacquire_region_after_handoff()

        assert not display.is_reserved
        assert not isinstance(display.output, ReservedOutput)

    def test_callers_render_through_the_backend_while_suspended(self) -> None:
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)
        display.acquire()
        display.release_region_for_handoff()
        assert display.output is output


class TestFailedAcquisitionReturnsTheLease:
    """A lease stranded by a failure makes every later acquire() a no-op at depth two, which
    never retries the installation and never reports why."""

    def test_the_lease_is_returned_when_cleanup_fails_as_well(self) -> None:
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)

        def always_fails(_sequence: str) -> None:
            raise OSError("terminal is gone")

        display.terminal.write_margin_change = always_fails  # type: ignore[method-assign]
        with pytest.raises(OSError, match="terminal is gone"):
            display.acquire()
        assert display.lease_depth == 0

    def test_a_recovered_terminal_can_be_acquired_after_a_total_failure(self) -> None:
        output, stream = make_output(rows=24)
        display = TerminalDisplay(output)

        failing = True

        def sometimes_fails(sequence: str) -> None:
            if failing:
                raise OSError("terminal is gone")
            PhysicalTerminal(output).write_margin_change(sequence)

        display.terminal.write_margin_change = sometimes_fails  # type: ignore[method-assign]
        with pytest.raises(OSError, match="terminal is gone"):
            display.acquire()

        failing = False
        stream.truncate(0), stream.seek(0)
        assert display.acquire()
        assert display.lease_depth == 1
        assert stream.getvalue() == "\x1bD\x1b[1A\x1b7\x1b[1;23r\x1b8"

    def test_a_measurement_failure_returns_the_lease_too(self) -> None:
        """Measuring sits inside the rollback: an ioctl that fails must not strand a lease."""
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)

        def no_size() -> Size:
            raise OSError("ioctl failed")

        output.get_size = no_size  # type: ignore[method-assign]
        with pytest.raises(OSError, match="ioctl failed"):
            display.acquire()
        assert display.lease_depth == 0

    def test_the_original_failure_is_what_propagates(self) -> None:
        """A cleanup that also fails must not mask the error worth reading."""
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)

        def install_fails(_sequence: str) -> None:
            raise OSError("install failed")

        display.terminal.write_margin_change = install_fails  # type: ignore[method-assign]
        with pytest.raises(OSError, match="install failed"):
            display.acquire()


class TestHandoffFromAReleasedTerminal:
    """A terminal below the floor is released but still ours, and a guest can take it from
    that state. Recording ownership only when a region happened to be installed would let a
    later resize reinstall margins over the guest's screen."""

    def test_a_guest_can_take_a_terminal_that_is_below_the_floor(self) -> None:
        output, _stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        adapter = display.output
        screen.rows = 2
        display.reconfigure()
        assert not display.is_reserved

        adapter.enter_alternate_screen()
        screen.rows = 24
        assert not display.reconfigure(), "margins were reinstalled over the guest's screen"
        assert not display.is_reserved

    def test_the_guest_keeps_the_whole_screen(self) -> None:
        output, _stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        adapter = display.output
        screen.rows = 2
        display.reconfigure()
        adapter.enter_alternate_screen()
        screen.rows = 24
        display.reconfigure()
        assert adapter.get_size() == Size(rows=24, columns=80)

    def test_no_margin_sequence_reaches_the_guest(self) -> None:
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        adapter = display.output
        screen.rows = 2
        display.reconfigure()
        adapter.enter_alternate_screen()
        adapter.flush()
        screen.rows = 24
        stream.truncate(0), stream.seek(0)

        display.reconfigure()
        adapter.flush()
        assert stream.getvalue() == ""

    def test_the_reservation_is_established_when_the_guest_hands_it_back(self) -> None:
        """Suspending reconfiguration must not lose the resize that happened during it."""
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        adapter = display.output
        screen.rows = 2
        display.reconfigure()
        adapter.enter_alternate_screen()
        screen.rows = 24
        display.reconfigure()
        adapter.flush()
        stream.truncate(0), stream.seek(0)

        adapter.quit_alternate_screen()
        adapter.flush()
        assert display.is_reserved
        assert "\x1b[1;23r" in stream.getvalue()
        assert display.geometry is not None
        assert display.geometry.usable_rows == 23

    def test_a_handoff_without_a_lease_is_not_recorded(self) -> None:
        """Nothing was ours to hand over, so nothing may be reclaimed later."""
        output, _ = make_output(rows=24)
        display = TerminalDisplay(output)
        display.release_region_for_handoff()
        assert display.acquire()
        assert display.is_reserved


class TestHandoffReturnRestoresEverything:
    """Coming back is an ordinary reconfiguration. Installing margins without rebinding the
    adapter leaves a reserved terminal whose callers hold the plain backend -- and therefore
    unbounded erases running over the reserved row."""

    def test_the_adapter_is_rebound_when_the_region_comes_back(self) -> None:
        output, _stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        adapter = display.output
        screen.rows = 2
        display.reconfigure()
        adapter.enter_alternate_screen()
        screen.rows = 24
        adapter.quit_alternate_screen()

        assert display.is_reserved
        assert isinstance(display.output, ReservedOutput), "callers were left on the backend"
        assert display.output.get_size() == Size(rows=23, columns=80)

    def test_erases_through_the_returned_output_are_bounded(self) -> None:
        """The failure this guards against destroys the reserved row outright."""
        output, stream, screen = make_resizable_output(rows=24, columns=80)
        display = TerminalDisplay(output)
        display.acquire()
        adapter = display.output
        screen.rows = 2
        display.reconfigure()
        adapter.enter_alternate_screen()
        screen.rows = 24
        adapter.quit_alternate_screen()

        display.output.flush()
        stream.truncate(0), stream.seek(0)
        display.output.erase_down()
        display.output.flush()
        assert stream.getvalue() == "\x1b[0m\x1b[23M"
        assert "\x1b[J" not in stream.getvalue()

    def test_an_unqualified_backend_is_still_unqualified_after_a_handoff(self) -> None:
        """A refused acquisition still holds a lease, so the handoff flag can be set for a
        backend that was never eligible. Capability has to be re-checked, not assumed."""
        display = TerminalDisplay(DummyOutput())
        assert not display.acquire()
        assert display.lease_depth == 1

        display.release_region_for_handoff()
        display.reacquire_region_after_handoff()

        assert not display.is_reserved
        assert display.geometry is None
        assert display.output is display.terminal.output
