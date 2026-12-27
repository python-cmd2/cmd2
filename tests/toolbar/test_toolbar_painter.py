"""Tests for laying toolbar content out as display cells.

Cells, not string length: a frame is a grid of what the terminal will show, so that comparing
two frames answers "will the user see a difference" rather than "did the Python string
change". Wide characters occupy two cells, combining characters occupy none of their own, and
a wide character is never split across the right edge.
"""

import io
import re
import sys
import threading
from typing import Any

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import AnyFormattedText
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import BaseStyle, DummyStyle, DynamicStyle, Style

from cmd2.toolbar import toolbar_painter
from cmd2.toolbar.terminal_display import TerminalDisplay
from cmd2.toolbar.terminal_transaction import TerminalLock
from cmd2.toolbar.toolbar_painter import Cell, ToolbarFrame, ToolbarPainter

from .support import LAST_BLANK, current_transaction


def text_of(frame: ToolbarFrame, row: int = 0) -> str:
    """Join one row's cells into the text a terminal would show."""
    return "".join(cell.char for cell in frame.rows[row])


def styles_of(frame: ToolbarFrame, row: int = 0) -> list[str]:
    """List one row's per-cell styles."""
    return [cell.style for cell in frame.rows[row]]


class TestShape:
    @pytest.mark.parametrize(
        ("content", "width", "height", "expected"),
        [
            ("\nSTATUS", 8, 1, ["       …"]),
            ("STATUS\nnext", 8, 1, ["STATUS …"]),
            ("abcd", 4, 1, ["abcd"]),
            ("abcde", 4, 1, ["abc…"]),
            ("abcdef\nxy", 4, 2, ["abc…", "xy  "]),
            ("a\nb\nc\nd", 4, 3, ["a   ", "b   ", "c  …"]),
            ("abc\n\nx", 4, 1, ["abc…"]),
            ("广", 1, 1, ["…"]),
            ("a广x", 3, 1, ["a …"]),
            ("e\u0301abc", 3, 1, ["e\u0301a…"]),
            ("abx\u0301", 3, 1, ["abx\u0301"]),
            ("abcde\u0301\nz", 4, 2, ["abc…", "z   "]),
            ("\tX\ny", 4, 2, ["   …", "y   "]),
            ("abcdefgh x", 8, 1, ["abcdefg…"]),
        ],
    )
    def test_truncation_is_visible_and_does_not_wrap(self, content, width, height, expected) -> None:
        frame = ToolbarFrame.build(content, width=width, height=height)
        assert [text_of(frame, row) for row in range(height)] == expected
        assert all(len(row) == width for row in frame.rows)

    @pytest.mark.parametrize(
        ("content", "width", "height", "expected"),
        [
            ("abcdefgh\t", 8, 1, ["abcdefgh"]),
            ("abcdefgh  ", 8, 1, ["abcdefgh"]),
            ("abc".ljust(12), 8, 1, ["abc     "]),
            ("status".center(10), 8, 1, ["  status"]),
            ("abcdefgh \u0301", 8, 1, ["abcdefgh"]),
            ("Ready\n", 8, 1, ["Ready   "]),
            ("abc\n", 4, 1, ["abc "]),
            ("abc\n   ", 4, 1, ["abc "]),
            ("abc\n\t\n", 4, 1, ["abc "]),
            ("abc\n\u200b", 4, 1, ["abc "]),
        ],
    )
    def test_omitted_whitespace_is_not_truncation(self, content, width, height, expected) -> None:
        """Only content the user would have seen earns the indicator.

        Padding to the column count with ``ljust``, a trailing tab, and the newline that ends
        ``Console.export_text()`` all overflow by cells nobody can see. Marking those replaces
        a real character with an ellipsis to announce that nothing was lost.
        """
        frame = ToolbarFrame.build(content, width=width, height=height)
        assert [text_of(frame, row) for row in range(height)] == expected

    def test_an_omitted_line_holding_only_escape_fragments_is_not_truncation(self) -> None:
        """Escape fragments are never drawn, so a line made of them omits nothing visible."""
        content = [("", "abc\n"), ("[ZeroWidthEscape]", "\x1b[6n")]
        frame = ToolbarFrame.build(content, width=4, height=1)
        assert text_of(frame) == "abc "

    def test_a_combining_mark_after_a_dropped_character_is_dropped_with_it(self) -> None:
        """Its base is gone, so attaching it to the last retained cell would mark the wrong one."""
        frame = ToolbarFrame.build("abcdefghi\u0301", width=8, height=1)
        assert text_of(frame) == "abcdefg…"
        frame = ToolbarFrame.build("abcdefgh \u0301", width=8, height=1)
        assert frame.rows[0][7].char == "h"

    def test_a_frame_is_always_exactly_its_declared_size(self) -> None:
        frame = ToolbarFrame.build("hi", width=10, height=2)
        assert len(frame.rows) == 2
        assert all(len(row) == 10 for row in frame.rows)

    def test_short_content_is_padded_with_default_style_spaces(self) -> None:
        """The pad is what overwrites a longer previous frame; it is part of the content."""
        frame = ToolbarFrame.build([("class:toolbar", "hi")], width=5, height=1, default_style="class:toolbar")
        assert text_of(frame) == "hi   "
        assert styles_of(frame) == ["class:toolbar"] * 5

    def test_content_wider_than_the_terminal_is_clipped(self) -> None:
        frame = ToolbarFrame.build("abcdef", width=3, height=2)
        assert text_of(frame, 0) == "ab…"
        assert text_of(frame, 1) == "   "

    def test_content_taller_than_the_band_is_truncated(self) -> None:
        """Growing past the band is a geometry transition, never a write outside it."""
        frame = ToolbarFrame.build("one\ntwo\nthree", width=10, height=2)
        assert text_of(frame, 0) == "one       "
        assert text_of(frame, 1) == "two      …"

    def test_an_explicit_newline_starts_a_row(self) -> None:
        frame = ToolbarFrame.build("a\nb", width=3, height=2)
        assert text_of(frame, 0) == "a  "
        assert text_of(frame, 1) == "b  "

    def test_empty_content_is_a_blank_frame(self) -> None:
        frame = ToolbarFrame.build("", width=4, height=1)
        assert text_of(frame) == "    "

    def test_frames_with_the_same_cells_are_equal(self) -> None:
        assert ToolbarFrame.build("hi", width=4, height=1) == ToolbarFrame.build("hi", width=4, height=1)

    def test_a_style_only_change_is_not_equal(self) -> None:
        """Same text, different attributes, is a visible change and must not compare equal."""
        plain = ToolbarFrame.build([("", "hi")], width=4, height=1)
        bold = ToolbarFrame.build([("bold", "hi")], width=4, height=1)
        assert plain != bold


class TestStyles:
    def test_each_fragment_styles_its_own_cells(self) -> None:
        frame = ToolbarFrame.build([("bold", "ab"), ("italic", "c")], width=4, height=1, default_style="base")
        assert styles_of(frame) == ["bold", "bold", "italic", "base"]

    def test_the_text_style_is_under_the_style_of_every_fragment(self) -> None:
        """As a window's style is: text in a bar keeps the bar, whatever style of its own it has."""
        frame = ToolbarFrame.build(
            [("bold", "ab"), ("", "c")], width=5, height=1, default_style="bar", text_style="bar bar.text"
        )
        assert [style.split() for style in styles_of(frame)] == [
            ["bar", "bar.text", "bold"],
            ["bar", "bar.text", "bold"],
            ["bar", "bar.text"],
            ["bar"],
            ["bar"],
        ]

    def test_a_zero_width_escape_fragment_is_dropped(self) -> None:
        """Passing arbitrary cursor control through the painter would move the real cursor."""
        content = [("", "a"), ("[ZeroWidthEscape]", "\x1b[6n"), ("", "b")]
        frame = ToolbarFrame.build(content, width=4, height=1)
        assert text_of(frame) == "ab  "

    def test_a_mouse_handler_fragment_keeps_its_text_and_style(self) -> None:
        """Handlers are not supported in the band; the visible part still renders."""
        content = [("bold", "click", lambda event: None)]
        frame = ToolbarFrame.build(content, width=6, height=1)
        assert text_of(frame) == "click "
        assert styles_of(frame)[0] == "bold"


class TestCellWidths:
    def test_a_wide_character_occupies_two_cells(self) -> None:
        frame = ToolbarFrame.build("广", width=4, height=1)
        assert frame.rows[0][0].char == "广"
        assert frame.rows[0][1].char == ""
        assert frame.rows[0][1].is_continuation is True
        assert text_of(frame) == "广  "

    def test_a_wide_character_is_never_split_at_the_right_edge(self) -> None:
        """A wide character that does not fit is clipped whole and marked; nothing wraps."""
        frame = ToolbarFrame.build("a广", width=2, height=2)
        assert text_of(frame, 0) == "a…"
        assert text_of(frame, 1) == "  "

    def test_the_truncation_indicator_uses_the_default_style(self) -> None:
        frame = ToolbarFrame.build([("bold", "a广")], width=2, height=2, default_style="base")
        assert styles_of(frame, 0) == ["bold", "base"]

    def test_the_truncation_indicator_is_a_module_constant(self, monkeypatch) -> None:
        """U+2026 is ambiguous-width; a terminal that draws it two columns wide needs a substitute."""
        monkeypatch.setattr(toolbar_painter, "TRUNCATION_INDICATOR", "~")
        frame = ToolbarFrame.build("abcde", width=4, height=1)
        assert text_of(frame) == "abc~"

    def test_a_combining_character_joins_the_cell_before_it(self) -> None:
        frame = ToolbarFrame.build("e\u0301x", width=4, height=1)
        assert frame.rows[0][0].char == "e\u0301"
        assert frame.rows[0][1].char == "x"

    def test_a_leading_combining_character_is_drawn_on_a_space(self) -> None:
        """There is nothing to combine with, and a cell drawn in zero columns would put every
        later cell one column right of where the terminal shows it.
        """
        frame = ToolbarFrame.build("\u0301xy", width=3, height=1)
        assert [cell.char for cell in frame.rows[0]] == [" \u0301", "x", "y"]
        assert all(cell.width == 1 for cell in frame.rows[0])

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            ("a\x1b[2Jb", "a^[[2Jb "),
            ("a\x07b", "a^Gb    "),
            ("a\x85b", "a<85>b  "),
            ("a\x7fb", "a^?b    "),
            ("a\x00b", "a^@b    "),
        ],
    )
    def test_control_characters_are_shown_in_caret_notation(self, content, expected) -> None:
        """Raw control from a plain string would otherwise be executed inside the band.

        The renderer shows ``^[`` for an escape; the painter shows the same thing, so the two
        modes agree and a stray sequence in a callback cannot clear the screen.
        """
        frame = ToolbarFrame.build(content, width=8, height=1)
        assert text_of(frame) == expected

    def test_control_characters_carry_the_renderer_s_style_class(self) -> None:
        frame = ToolbarFrame.build([("bold", "a\x1bb")], width=4, height=1)
        assert styles_of(frame) == ["bold", "bold class:control-character", "bold class:control-character", "bold"]

    def test_a_tab_advances_to_the_next_tab_stop(self) -> None:
        frame = ToolbarFrame.build("a\tb", width=12, height=1)
        assert text_of(frame) == "a       b   "

    def test_a_carriage_return_does_not_reach_the_terminal(self) -> None:
        """A stray CR would move the cursor within the band rather than print."""
        frame = ToolbarFrame.build("a\rb", width=4, height=1)
        assert text_of(frame) == "ab  "


class TestValidation:
    def test_a_frame_needs_a_positive_width(self) -> None:
        with pytest.raises(ValueError, match="width"):
            ToolbarFrame.build("hi", width=0, height=1)

    def test_a_frame_needs_a_positive_height(self) -> None:
        with pytest.raises(ValueError, match="height"):
            ToolbarFrame.build("hi", width=4, height=0)

    def test_a_cell_reports_its_display_width(self) -> None:
        assert Cell("a", "").width == 1
        assert Cell("广", "").width == 2
        assert Cell("", "", is_continuation=True).width == 0

    def test_a_frame_reports_its_own_size(self) -> None:
        frame = ToolbarFrame.build("hi", width=6, height=2)
        assert (frame.height, frame.width) == (2, 6)

    def test_an_empty_frame_reports_zero_width(self) -> None:
        assert ToolbarFrame(rows=()).width == 0

    def test_a_tab_is_clipped_when_it_reaches_the_edge(self) -> None:
        """Tab expansion cannot spill into the next reserved row."""
        frame = ToolbarFrame.build("a\tb", width=4, height=3)
        assert text_of(frame, 0) == "a  …"
        assert text_of(frame, 1) == "    "
        assert text_of(frame, 2) == "    "

    def test_a_combining_mark_after_a_wide_character_joins_that_character(self) -> None:
        """Attaching it to the continuation cell instead shifts every later column."""
        frame = ToolbarFrame.build("广́x", width=6, height=1)
        assert frame.rows[0][0].char == "广́"
        assert frame.rows[0][1].is_continuation is True
        assert frame.rows[0][2].char == "x"


class ResizableDisplay(TerminalDisplay):
    """A display whose terminal can be resized between preparing and painting."""

    def __init__(self, output: Vt100_Output, screen: dict[str, int], reserved_rows: int = 1) -> None:
        super().__init__(output, reserved_rows=reserved_rows)
        self._screen = screen

    def resize(self, rows: int) -> None:
        """Change the terminal's height and re-establish the reservation."""
        self._screen["rows"] = rows
        self.reconfigure()


class RecordingStream(io.StringIO):
    """The terminal end of the backend, recording what reached it and when.

    Deliberately a stream rather than an ``Output`` subclass: backend capability is decided by
    exact class identity, so a subclassed backend would never be granted a reservation, and
    every test here would pass for the wrong reason.
    """

    def __init__(self) -> None:
        super().__init__()
        self.flushes = 0
        self.transaction_during_write: list[object] = []

    def write(self, text: str) -> int:
        self.transaction_during_write.append(current_transaction())
        return super().write(text)

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


class Harness:
    """A painter over a real reservation, and the stream the terminal receives."""

    def __init__(
        self,
        rows: int = 24,
        columns: int = 5,
        reserved: int = 1,
        style: BaseStyle | None = None,
    ) -> None:
        self.stream = RecordingStream()
        self.screen = {"rows": rows, "columns": columns}
        self.output = Vt100_Output(self.stream, lambda: Size(rows=self.screen["rows"], columns=self.screen["columns"]))
        self.display = ResizableDisplay(self.output, self.screen, reserved_rows=reserved)
        assert self.display.acquire() is True
        self.painter = ToolbarPainter(
            display=self.display,
            lock=TerminalLock(),
            style=style or DummyStyle(),
            color_depth=lambda: ColorDepth.DEPTH_8_BIT,
        )
        self.clear()

    def clear(self) -> None:
        """Discard everything written so far."""
        self.stream.truncate(0)
        self.stream.seek(0)

    def written(self) -> str:
        """Everything written since the last clear."""
        return self.stream.getvalue()

    def visible(self) -> str:
        """What was written, with attribute changes stripped out."""
        return re.sub(r"\x1b\[[0-9;]*m", "", self.stream.getvalue())

    def paint(self, content: AnyFormattedText) -> bool:
        """Prepare and paint content in one step, as a refresh would."""
        prepared = self.painter.prepare(lambda: content)
        assert prepared is not None
        return self.painter.paint(prepared)


class TestPainting:
    def test_the_first_paint_writes_the_whole_band_on_the_last_row(self) -> None:
        harness = Harness()
        assert harness.paint("hi") is True
        assert "\x1b[9999;1H" in harness.visible()
        assert f"hi  {LAST_BLANK}" in harness.visible()

    def test_a_multirow_band_writes_each_row_as_far_above_the_last_as_it_is(self) -> None:
        harness = Harness(columns=2, reserved=2)
        harness.paint("ab\ncd")
        written = harness.visible()
        assert "\x1b[9999;1H\x1b[1Aab" in written
        assert "\x1b[9999;1Hcd" in written

    @pytest.mark.parametrize("rows", [4, 6])
    def test_the_band_is_on_the_last_rows_of_a_terminal_which_has_grown_since(self, rows: int) -> None:
        """A terminal reads what is written to it later, and its window can be taller by then."""
        import pyte

        harness = Harness(rows=4, columns=2, reserved=2)
        harness.paint("ab\ncd")
        screen = pyte.Screen(2, rows)
        terminal = pyte.Stream(screen)
        terminal.feed("\x1b[2;1H" + harness.written())
        assert screen.display == ["  "] * (rows - 2) + ["ab", "cd"]
        assert (screen.cursor.y, screen.cursor.x) == (1, 0)

    def test_a_full_paint_makes_room_in_a_terminal_which_has_shrunk_since(self) -> None:
        """The band's rows can hold output by the time the terminal reads the paint."""
        import pyte

        harness = Harness(rows=6, columns=2, reserved=2)
        harness.clear()
        harness.paint("ab\ncd")
        screen = pyte.HistoryScreen(2, 4)
        terminal = pyte.Stream(screen)
        terminal.feed("1\r\n2\r\n3\r\n> " + harness.written())
        assert [row[0].data for row in screen.history.top] + screen.display == ["1", "2", "3 ", "> ", "ab", "cd"]
        assert (screen.cursor.y, screen.cursor.x) == (1, 1)

    def test_a_band_which_may_be_lost_is_painted_in_full_once(self) -> None:
        harness = Harness()
        harness.paint("hi")
        harness.display.band_may_be_lost = True
        harness.clear()
        assert harness.paint("hi") is True
        assert f"\x1b[9999;1Hhi  {LAST_BLANK}" in harness.visible()
        assert harness.paint("hi") is False

    def test_a_paint_of_what_changed_leaves_the_region_alone(self) -> None:
        harness = Harness()
        harness.paint("hi")
        harness.clear()
        harness.paint("ho")
        assert "r" not in re.sub(r"\x1b\[[0-9;]*m", "", harness.written())

    def test_an_unchanged_frame_emits_nothing(self) -> None:
        """Same cells and attributes: the toolbar produces no output at all."""
        harness = Harness()
        harness.paint("hi")
        harness.clear()
        flushes = harness.stream.flushes
        assert harness.paint("hi") is False
        assert harness.written() == ""
        assert harness.stream.flushes == flushes

    def test_only_the_changed_run_is_rewritten(self) -> None:
        harness = Harness()
        harness.paint("abcd")
        harness.clear()
        harness.paint("abXd")
        written = harness.visible()
        assert "\x1b[9999;3HX" in written
        assert "abX" not in written

    def test_nothing_is_cleared_before_painting(self) -> None:
        """An erase before the write is exactly the flicker this design exists to remove."""
        harness = Harness()
        harness.paint("abcd")
        harness.paint("z")
        written = harness.written()
        for erase in ("\x1b[K", "\x1b[0K", "\x1b[2K", "\x1b[J", "\x1b[M"):
            assert erase not in written

    def test_a_control_character_never_reaches_the_terminal_raw(self) -> None:
        """The frame test proves the layout; this proves the wire, which is what matters."""
        harness = Harness(columns=12)
        harness.paint("a\x1b[2Jb")
        written = harness.written()
        assert "\x1b[2J" not in written
        assert "a^[[2Jb" in harness.visible()

    def test_a_shorter_frame_pads_its_tail_rather_than_erasing_it(self) -> None:
        harness = Harness()
        harness.paint("abcd")
        harness.clear()
        harness.paint("z")
        # The final column was already blank in the previous frame, so it is not rewritten:
        # the run stops where the difference does.
        assert "\x1b[9999;1Hz   " in harness.visible()

    def test_only_windows_is_sent_a_no_break_space(self) -> None:
        harness = Harness()
        harness.paint("hi")
        last = "\xa0" if sys.platform == "win32" else " "
        assert f"hi  {last}\x1b[" in harness.visible()

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            pytest.param("one\ntwo", ["one  ", "two \xa0"], id="padding"),
            pytest.param("one", ["one  ", "    \xa0"], id="an empty last row"),
            pytest.param([("", "one\n"), ("bold", "two  ")], ["one  ", "two \xa0"], id="blanks of the content"),
            pytest.param("one\nabcde", ["one  ", "abcde"], id="text up to the edge"),
        ],
    )
    def test_the_band_ends_in_no_blank_which_windows_would_skip(self, monkeypatch, content, expected) -> None:
        """Its pseudo console skips the blanks a window's last row ends in, highlighted or not."""
        monkeypatch.setattr(toolbar_painter, "_LAST_BLANK", "\xa0")
        harness = Harness(reserved=2)
        harness.paint(content)
        painted = re.findall(r"\x1b\[9999;1H(?:\x1b\[1A)?([^\x1b]+)", harness.visible())
        assert painted == expected

    def test_the_last_blank_is_not_a_change_of_the_frame(self, monkeypatch) -> None:
        monkeypatch.setattr(toolbar_painter, "_LAST_BLANK", "\xa0")
        harness = Harness()
        harness.paint("ab")
        assert harness.painter.last_frame == ToolbarFrame.build("ab", width=5, height=1)
        harness.clear()
        assert harness.paint("ab") is False
        harness.paint("abcde")
        harness.clear()
        harness.paint("ab")
        assert "\x1b[9999;3H  \xa0" in harness.visible()

    def test_a_blank_before_the_last_column_is_written_as_it_is(self, monkeypatch) -> None:
        monkeypatch.setattr(toolbar_painter, "_LAST_BLANK", "\xa0")
        harness = Harness()
        harness.paint("abcde")
        harness.clear()
        harness.paint("a cde")
        assert "\x1b[9999;2H \x1b[" in harness.visible()

    def test_a_style_only_change_repaints_those_cells(self) -> None:
        # A real style, not DummyStyle: under DummyStyle "bold" and "" resolve to the same
        # attributes, so the terminal would show the same thing and not painting is correct.
        harness = Harness(style=Style.from_dict({}))
        harness.paint([("", "hi")])
        harness.clear()
        assert harness.paint([("bold", "hi")]) is True
        assert "hi" in harness.visible()

    def test_a_wide_character_is_replaced_as_a_whole(self) -> None:
        """Both of its cells change together, so a run never begins on the right half."""
        harness = Harness()
        harness.paint("a广b")
        harness.clear()
        harness.paint("aXYb")
        assert "\x1b[9999;2HXY" in harness.visible()

    def test_replacing_one_wide_character_with_another_repaints_both_cells(self) -> None:
        """The two halves compare equal, so the run has to be extended over the second one."""
        harness = Harness()
        harness.paint("a广b")
        harness.clear()
        assert harness.paint("a国b") is True
        assert "\x1b[9999;2H国" in harness.visible()

    def test_the_cursor_is_saved_and_restored_around_the_paint(self) -> None:
        harness = Harness()
        harness.paint("hi")
        written = harness.written()
        assert written.startswith("\x1b7")
        assert written.endswith("\x1b8")

    def test_autowrap_is_disabled_during_the_paint_and_restored(self) -> None:
        """Writing the last column with autowrap on would push the band into another row."""
        harness = Harness()
        harness.paint("hi")
        written = harness.written()
        assert written.index("\x1b[?7l") < written.index("\x1b[9999;1H")
        assert written.index("\x1b[?7h") > written.index("\x1b[9999;1H")

    def test_the_paint_is_flushed(self) -> None:
        harness = Harness()
        harness.paint("hi")
        assert harness.stream.flushes >= 1

    def test_every_write_happens_inside_a_terminal_transaction(self) -> None:
        harness = Harness()
        harness.stream.transaction_during_write.clear()
        harness.paint("hi")
        assert harness.stream.transaction_during_write
        assert all(state is not None for state in harness.stream.transaction_during_write)

    def test_invalidating_forces_a_full_repaint(self) -> None:
        """After recovery the terminal's contents are unknown, so the diff baseline is gone."""
        harness = Harness()
        harness.paint("hi")
        harness.painter.invalidate()
        harness.clear()
        assert harness.paint("hi") is True
        assert f"\x1b[9999;1Hhi  {LAST_BLANK}" in harness.visible()

    def test_a_geometry_change_forces_a_full_repaint(self) -> None:
        """The band moved; cells matching the old frame are not on the screen any more."""
        harness = Harness()
        harness.paint("hi")
        harness.display.resize(12)
        harness.clear()
        assert harness.paint("hi") is True
        assert f"\x1b[9999;1Hhi  {LAST_BLANK}" in harness.visible()

    @pytest.mark.parametrize("prepare_while_inactive", [False, True])
    def test_reacquiring_the_same_band_repaints_all_cells(self, prepare_while_inactive: bool) -> None:
        """Returning from fallback must not reuse cells painted before the reservation ended."""
        harness = Harness(rows=3)
        assert harness.paint("hi") is True
        harness.display.resize(2)
        assert not harness.display.is_reserved
        if prepare_while_inactive:
            assert harness.painter.prepare(lambda: "hi") is None
        harness.display.resize(3)
        harness.clear()
        assert harness.paint("hi") is True
        assert f"\x1b[9999;1Hhi  {LAST_BLANK}" in harness.visible()
        harness.clear()
        assert harness.paint("hi") is False
        assert harness.written() == ""

    def test_empty_content_is_painted_rather_than_skipped(self) -> None:
        """An empty toolbar is an intentional visibility change and must reach the band."""
        harness = Harness()
        harness.paint("hi")
        harness.clear()
        assert harness.paint("") is True
        # Only the two cells that held text are rewritten; the rest of the band was already
        # blank. Blanking by writing spaces is a paint, not an erase.
        assert "\x1b[9999;1H  " in harness.visible()


class TestOwnershipValidation:
    def test_a_paint_is_refused_when_the_terminal_changed_between_prepare_and_paint(self) -> None:
        """The band prepared for row 24 is in the command area once the terminal grows."""
        harness = Harness(rows=24)
        prepared = harness.painter.prepare(lambda: "hi")
        assert prepared is not None
        harness.display.resize(40)
        harness.clear()
        assert harness.painter.paint(prepared) is False
        assert harness.written() == ""

    def test_a_refused_paint_does_not_become_the_baseline(self) -> None:
        """Publishing it would make the next diff skip changes the terminal never received."""
        harness = Harness(rows=24)
        prepared = harness.painter.prepare(lambda: "hi")
        assert prepared is not None
        harness.display.resize(40)
        harness.painter.paint(prepared)
        assert harness.painter.last_frame is None

    def test_a_paint_is_refused_while_the_reservation_is_released(self) -> None:
        """With no reservation there is no band to own, and no rows to write into."""
        harness = Harness()
        prepared = harness.painter.prepare(lambda: "hi")
        assert prepared is not None
        harness.display.release()
        harness.clear()
        assert harness.painter.paint(prepared) is False
        assert harness.written() == ""

    def test_nothing_is_prepared_while_the_reservation_is_released(self) -> None:
        harness = Harness()
        harness.display.release()
        assert harness.painter.prepare(lambda: "hi") is None


class TestContentEvaluation:
    def test_the_callback_runs_outside_the_terminal_transaction(self) -> None:
        """Named rule 13.2: a content callback must never run while the terminal is held."""
        harness = Harness()
        seen: list[object] = []
        harness.painter.prepare(lambda: seen.append(current_transaction()) or "hi")
        assert seen == [None]

    def test_the_callback_runs_once_per_requested_refresh(self) -> None:
        harness = Harness()
        calls = 0

        def content() -> str:
            nonlocal calls
            calls += 1
            return "hi"

        harness.painter.prepare(content)
        assert calls == 1

    def test_a_failing_callback_keeps_the_last_good_frame(self) -> None:
        harness = Harness(columns=6)
        harness.paint("good")
        good = harness.painter.last_frame

        def boom() -> str:
            raise RuntimeError("callback failed")

        assert harness.painter.prepare(boom) is None
        assert harness.painter.last_frame == good
        assert "good" in harness.visible()

    def test_a_failing_callback_is_not_called_again(self) -> None:
        """Repeated failing updates would report the same error on every refresh."""
        harness = Harness()
        calls = 0

        def boom() -> str:
            nonlocal calls
            calls += 1
            raise RuntimeError("callback failed")

        harness.painter.prepare(boom)
        harness.painter.prepare(boom)
        assert calls == 1

    def test_the_error_is_reported_once(self) -> None:
        harness = Harness()

        def boom() -> str:
            raise RuntimeError("callback failed")

        harness.painter.prepare(boom)
        assert isinstance(harness.painter.take_pending_error(), RuntimeError)
        assert harness.painter.take_pending_error() is None

    def test_taking_the_error_lets_content_be_evaluated_again(self) -> None:
        """Reporting is what re-arms it: the user has been told, so a retry is not a loop."""
        harness = Harness(columns=12)
        failures = [True]

        def content() -> str:
            if failures[0]:
                raise RuntimeError("callback failed")
            return "recovered"

        harness.painter.prepare(content)
        harness.painter.take_pending_error()
        failures[0] = False
        prepared = harness.painter.prepare(content)
        assert prepared is not None
        assert "recovered" in "".join(cell.char for cell in prepared.frame.rows[0])


class TestResolvedStyles:
    def test_a_resolved_style_change_repaints_the_cells(self) -> None:
        """The class string is unchanged, but what the terminal shows is not."""
        rules = {"status": "fg:ansired"}
        style = DynamicStyle(lambda: Style.from_dict(dict(rules)))
        harness = Harness(style=style)

        content = [("class:status", "hi")]
        assert harness.paint(content) is True
        harness.clear()

        rules["status"] = "fg:ansiblue"
        assert harness.paint(content) is True
        assert "hi" in harness.visible()

    def test_an_unchanged_resolved_style_still_emits_nothing(self) -> None:
        style = DynamicStyle(lambda: Style.from_dict({"status": "fg:ansired"}))
        harness = Harness(style=style)
        content = [("class:status", "hi")]
        harness.paint(content)
        harness.clear()
        assert harness.paint(content) is False
        assert harness.written() == ""


class BlockingStream(io.StringIO):
    """A stream whose first write blocks until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.armed = False
        self.blocked = threading.Event()
        self.entered = threading.Event()

    def write(self, text: str) -> int:
        if self.armed and not self.entered.is_set():
            self.entered.set()
            self.blocked.wait(timeout=5)
        return super().write(text)


class TestBackpressure:
    def test_paint_preserves_transaction_order_with_blocked_sink(self) -> None:
        """Named test 13.2: a blocked writer holds the terminal, and nothing slips past it."""
        stream = BlockingStream()
        screen = {"rows": 24, "columns": 5}
        output = Vt100_Output(stream, lambda: Size(rows=screen["rows"], columns=screen["columns"]))
        display = ResizableDisplay(output, screen)
        assert display.acquire() is True
        lock = TerminalLock()
        painter = ToolbarPainter(
            display=display,
            lock=lock,
            style=DummyStyle(),
            color_depth=lambda: ColorDepth.DEPTH_8_BIT,
        )
        order: list[str] = []
        # Arm only now: the reservation's own margin write happens during setup, and blocking
        # that would stall the harness rather than the case under test.
        stream.truncate(0)
        stream.seek(0)
        stream.armed = True

        def command_output() -> None:
            with lock.transaction("managed write"):
                order.append("write start")
                output.write("output from a command\n")
                output.flush()
                order.append("write end")

        ready = threading.Event()

        def toolbar_paint() -> None:
            prepared = painter.prepare(lambda: "hi")
            assert prepared is not None
            ready.set()
            painter.paint(prepared)
            order.append("paint end")

        writer = threading.Thread(target=command_output)
        writer.start()
        assert stream.entered.wait(timeout=5)

        painter_thread = threading.Thread(target=toolbar_paint)
        painter_thread.start()
        assert ready.wait(timeout=5)
        # The painter has its frame and is asking for the terminal, but the blocked writer
        # holds it, so not one byte of the band can have reached the stream.
        assert "\x1b7" not in stream.getvalue()

        stream.blocked.set()
        writer.join(timeout=5)
        painter_thread.join(timeout=5)

        assert order == ["write start", "write end", "paint end"]
        written = stream.getvalue()
        assert written.index("output from a command") < written.index("\x1b7")


class PartialWriteStream(io.StringIO):
    """Writes a prefix of one flushed batch and then fails, as a real terminal can.

    A test that replaces ``paint`` entirely never emits anything, so it cannot see what a
    half-written batch leaves behind. The backend buffers a whole paint and flushes it in one
    ``write``, so cutting that write short is what puts the terminal into the state this is
    about: autowrap off, cursor in the band, nothing restored. Only the batches with the given text
    in them are counted: by default those which paint, and not those which take the band's rows.
    """

    def __init__(self, fail_on: int, containing: str = "\x1b[?7l", keep: int = 12) -> None:
        super().__init__()
        self._fail_on = fail_on
        self._containing = containing
        self._keep = keep

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if self._containing in text:
            self._fail_on -= 1
            if self._fail_on == 0:
                super().write(text[: self._keep])
                raise OSError("terminal went away")
        return super().write(text)


class TestPartialPaint:
    def make(self, fail_on: int = 1, **kwargs: str) -> tuple[ToolbarPainter, PartialWriteStream, Any]:
        """Build a painter over a terminal that fails part-way through one paint."""
        stream = PartialWriteStream(fail_on, **kwargs)
        screen = {"rows": 24, "columns": 5}
        output = Vt100_Output(stream, lambda: Size(rows=screen["rows"], columns=screen["columns"]))
        display = ResizableDisplay(output, screen)
        assert display.acquire() is True
        painter = ToolbarPainter(
            display=display,
            lock=TerminalLock(),
            style=DummyStyle(),
            color_depth=lambda: ColorDepth.DEPTH_8_BIT,
        )
        return painter, stream, display

    def test_a_partial_paint_restores_wrap_and_cursor_state(self) -> None:
        """Leaving autowrap off would make the next ordinary line wrap where it should not."""
        painter, stream, _display = self.make()
        prepared = painter.prepare(lambda: "hi")
        assert prepared is not None
        with pytest.raises(OSError, match="terminal went away"):
            painter.paint(prepared)

        written = stream.getvalue()
        assert "\x1b[?7l" in written  # the paint really did start emitting
        assert written.endswith("\x1b[?7h\x1b8")  # and the cleanup really did finish it

    def test_a_partial_paint_discards_the_baseline(self) -> None:
        """Some cells were overwritten and some were not; what the band shows is unknown."""
        painter, _stream, _display = self.make(fail_on=2)
        first = painter.prepare(lambda: "hi")
        assert first is not None
        assert painter.paint(first) is True
        assert painter.last_frame is not None

        second = painter.prepare(lambda: "zz")
        assert second is not None
        with pytest.raises(OSError, match="terminal went away"):
            painter.paint(second)
        assert painter.last_frame is None

    def test_the_next_paint_after_a_failure_is_a_full_one(self) -> None:
        """A diff against the discarded baseline would skip the cells that never arrived."""
        painter, stream, _display = self.make(fail_on=2)
        first = painter.prepare(lambda: "hi")
        assert first is not None
        painter.paint(first)

        second = painter.prepare(lambda: "zz")
        assert second is not None
        with pytest.raises(OSError, match="terminal went away"):
            painter.paint(second)

        stream.truncate(0)
        stream.seek(0)
        again = painter.prepare(lambda: "hi")
        assert again is not None
        assert painter.paint(again) is True
        # The whole band, from its first column: not just the cells that differ from "hi".
        assert f"\x1b[9999;1Hhi  {LAST_BLANK}" in re.sub(r"\x1b\[[0-9;]*m", "", stream.getvalue())

    @pytest.mark.parametrize(
        ("containing", "expected"),
        [
            pytest.param("hello", "hello", id="what another writer left"),
            pytest.param("\x1b[r", "hello\x1b7\x1b[r\x1b8", id="making room"),
        ],
    )
    def test_a_failure_before_any_paint_bytes_restores_nothing(self, containing, expected) -> None:
        """The initial flush drains another writer; this paint has saved no cursor yet.

        DECRC would return to whatever was saved last -- the margin change's cursor, from
        before the command that has been writing since -- and later output would then overwrite
        what is already on the screen.
        """
        painter, stream, display = self.make(containing=containing)
        prepared = painter.prepare(lambda: "hi")
        assert prepared is not None

        # Something else has buffered output, so the paint's opening flush has work to do.
        display.terminal.output.write("hello")
        stream.truncate(0)
        stream.seek(0)

        with pytest.raises(OSError, match="terminal went away"):
            painter.paint(prepared)

        assert stream.getvalue() == expected
        assert painter.last_frame is None
