"""Tests for the built-in pager view."""

import asyncio
import gc
import random
import re
import threading
import time
import tracemalloc
import weakref
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import to_filter
from prompt_toolkit.formatted_text import ANSI, fragment_list_to_text, to_formatted_text
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.input import DummyInput
from prompt_toolkit.input.typeahead import get_typeahead
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.key_binding.bindings.page_navigation import load_page_navigation_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout
from prompt_toolkit.layout.controls import UIContent
from prompt_toolkit.layout.screen import Char
from prompt_toolkit.layout.utils import explode_text_fragments
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.selection import SelectionType
from prompt_toolkit.styles import default_ui_style, merge_styles
from prompt_toolkit.utils import get_cwidth
from rich.console import Console
from rich.control import Control

from cmd2 import pager as pager_module
from cmd2.pager import Pager, _ChoppedContent, _keys_begun_by_escape, output_fits, text_columns
from cmd2.styles import Cmd2Style
from cmd2.theme import get_pt_theme


@pytest.mark.parametrize("chop", [False, True])
def test_pager_styles_and_wrapping(chop) -> None:
    pager = Pager("\x1b[31m" + "界" * 40 + "\x1b[0m\n", chop=chop)
    assert pager.text.text == "界" * 40
    assert pager.text.read_only
    assert "ansired" in line_getter(pager)(0)[0][0]


@pytest.mark.parametrize("chop", [False, True])
@pytest.mark.parametrize("terminator", ["\x1b\\", "\x07"], ids=["ST", "BEL"])
def test_pager_rich_hyperlinks(chop, terminator) -> None:
    # legacy_windows=False keeps rich from suppressing OSC 8 hyperlinks when the
    # tests run against a legacy Windows console.
    console = Console(force_terminal=True, color_system="standard", no_color=False, legacy_windows=False)
    with console.capture() as capture:
        console.print("[link=https://example.com][red]click here[/red][/link] after")
    captured = capture.get()
    assert "\x1b]8;" in captured
    captured = captured.replace("\x1b\\", terminator)

    pager = Pager(captured, chop=chop)
    assert pager.text.text == "click here after"
    assert "ansired" in line_getter(pager)(0)[0][0]
    assert output_fits(captured, len("click here after"), 1, chop=chop)
    assert not output_fits(captured, len("click here after") - 1, 1, chop=chop)


@pytest.mark.parametrize("chop", [False, True])
def test_output_fits_measures_styled_and_wide_text(chop) -> None:
    # Forty double-width characters occupy eighty columns, and styling them adds
    # escape sequences that must not count towards the measurement.
    text = "\x1b[31m" + "界" * 40 + "\x1b[0m\n"
    assert not output_fits(text, 20, 1, chop=chop)
    # Wrapping the line onto four rows fits; chopping keeps it one wide row that does not.
    assert output_fits(text, 20, 5, chop=chop) is (not chop)
    assert output_fits(text, 100, 1, chop=chop)


def parsed_whole(text: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """Return the text and styled lines prompt-toolkit makes of captured output parsed in one piece.

    This is what the pager showed when it parsed everything before showing anything.
    """
    fragments = to_formatted_text(ANSI(pager_module._OSC_RE.sub("", text).removesuffix("\n")))
    lines = [[(style, char) for style, char, *_ in line if char] for line in split_lines(fragments)]
    return fragment_list_to_text(fragments), lines


def shown_by_pager(text: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """Return the text of a pager's view, and each of its lines as the view styles it."""
    pager = Pager(text, chop=False)
    get_line = line_getter(pager)
    return pager.text.text, [by_character(get_line(number)) for number in range(pager.text.document.line_count)]


def shown_without_a_pager(text: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """Return the same without making the view, which takes a hundred times as long as what it is asked about."""
    styled, plain = pager_module._styled_and_plain(text)
    lines = pager_module._StyledText(styled)
    return plain, [by_character(lines.fragments(number, 0, len(line))) for number, line in enumerate(plain.split("\n"))]


def line_getter(pager):
    """Return a function which returns a line of a pager's text with its styles."""
    lines = pager.text.document.lines
    return lambda number: pager._control.styled.fragments(number, 0, len(lines[number]))


def by_character(fragments) -> list[tuple[str, str]]:
    """Return each character of a line with its style, which comes as the style and any number of characters."""
    return [(style, char) for style, text, *_ in fragments for char in text]


RICH = Console(force_terminal=True, color_system="truecolor", no_color=False, legacy_windows=False, width=60)


def rich_output(*renderables: object) -> str:
    with RICH.capture() as capture:
        for renderable in renderables:
            RICH.print(renderable)
    return capture.get()


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="nothing"),
        pytest.param("\n", id="one empty line"),
        pytest.param("plain\ntext\n\nwith a gap", id="plain text"),
        pytest.param("\x1b[31mred\x1b[0m plain \x1b[1;32mbold green\x1b[0m\nnext", id="styles closed on their line"),
        pytest.param("\x1b[31mred\nstill red\n\x1b[1mand bold\x1b[0m\nplain", id="a style left open across lines"),
        pytest.param("\x1b[31mred\n\x1b[39mdefault\n\x1b[4munderlined\nstill\x1b[m\nplain", id="styles ended without a reset"),
        pytest.param("\x1b[38;5;196mindexed\x1b[0m \x1b[38;2;1;2;3mtrue color\x1b[0m", id="indexed and true color"),
        pytest.param("a\x1b[5Cb\x1b[Cc", id="cursor forward becomes spaces"),
        pytest.param("a\x1b[2Kb\x1b[Hd", id="other control sequences"),
        pytest.param("a\x1bXb\x1b\nc", id="an escape which starts no control sequence"),
        pytest.param("a\x1b[31\nb\x1b[0mc", id="a newline inside a control sequence"),
        pytest.param("a\x1b[31", id="a control sequence cut short"),
        pytest.param("a\x1b", id="an escape cut short"),
        pytest.param("\x9b31mred\x9b0m plain \x9b2Cgap", id="one-character sequence introducer"),
        pytest.param("\x1b\x1b[31mnot red", id="an escape before a control sequence"),
        pytest.param("\u754c\x1b[31m\u754c\u754c\x1b[0m e\u0301 \U0001f600", id="wide and combining characters"),
        pytest.param("line\r\nwith\tcontrols\x00", id="other control characters"),
        pytest.param(
            rich_output("[bold red]bold red[/bold red] plain [link=https://example.com]linked[/link]"), id="Rich markup"
        ),
        pytest.param(rich_output("[on blue]" + "word " * 40), id="a Rich style wrapped over several lines"),
    ],
)
def test_pager_shows_what_parsing_the_whole_text_showed(text) -> None:
    """Parsing a line when it is shown gives the text and styles that parsing everything first gave."""
    assert shown_by_pager(text) == parsed_whole(text)


def test_pager_shows_what_parsing_the_whole_text_showed_for_arbitrary_input() -> None:
    """The same, for input nobody thought of: escapes and their parts in every order."""
    pieces = ["\x1b", "[", "0", "1", "3", "9", ";", "m", "C", "\x9b", "\r", "a", "\u754c", "\n", "\n"]
    whole = ["\x1b[31m", "\x1b[1m", "\x1b[4;32m", "\x1b[39m", "\x1b[22m", "\x1b[0m", "\x1b[m", "\x1b[0;33m"]
    randomizer = random.Random(1743)
    for _ in range(1000):
        text = "".join(randomizer.choices(pieces + whole, k=randomizer.randrange(24)))
        assert shown_without_a_pager(text) == parsed_whole(text), repr(text)


@pytest.mark.parametrize(
    ("sequence", "shown"),
    [
        pytest.param("\x1b[?25l", "", id="private"),
        pytest.param("\x9b?1049h", "", id="private, one-character introducer"),
        pytest.param("\x1b[>4;2m", "", id="private which ends as a style does"),
        pytest.param("\x1b[?3C", "", id="private which ends as cursor forward does"),
        pytest.param("\x1b[38:2::1:2:3m", "", id="parts of parameters"),
        pytest.param("\x1b[2 q", "", id="intermediate"),
        pytest.param("\x1b[3 C", "", id="intermediate and the end of cursor forward"),
        pytest.param("\x1b[?1$p", "", id="private and intermediate"),
        pytest.param("\x1b(B", "", id="character set"),
        pytest.param("\x1b[3C", "   ", id="cursor forward"),
        pytest.param("\x1b[C\x1b[0C", "", id="cursor forward by none"),
        # What ends a sequence too early is taken for its end.
        pytest.param("\x1b[?2\x00", "", id="cut short by a character"),
        pytest.param("\x1b[ 3", "3", id="cut short by a parameter"),
    ],
)
def test_pager_leaves_out_the_whole_of_a_control_sequence(sequence, shown) -> None:
    """prompt-toolkit's parser ends a sequence at the first character it does not know, and the rest of it was shown."""
    text = f"\x1b[31ma{sequence}b\x1b[0mc"
    red = [("ansired", char) for char in f"a{shown}b"]
    assert shown_by_pager(text) == (f"a{shown}bc", [[*red, ("", "c")]])
    assert pager_module.writable(text, styled=True) == f"\x1b[31ma{shown}b\x1b[0mc"
    assert pager_module.writable(text, styled=False) == f"a{shown}bc"
    # One the text ends in the middle of is left out too.
    for length in range(1, len(sequence) if not shown else 1):
        assert "\x1b" not in shown_by_pager("a" + sequence[:length])[0]


def test_pager_leaves_out_what_rich_hides_the_cursor_with() -> None:
    text = rich_output(Control.show_cursor(False), "hello", Control.show_cursor(True))
    assert "\x1b[?25l" in text
    assert shown_by_pager(text)[0].split() == ["hello"]
    assert pager_module.writable(text, styled=True).split() == ["hello"]


def test_pager_shows_no_part_of_an_escape_for_arbitrary_input() -> None:
    """No order of the parts of sequences gets one to a terminal, or leaves the styles of other text than is shown."""
    pieces = ["\x1b", "[", "\x9b", "?", ">", ":", ";", "3", " ", "$", "(", "m", "C", "h", "\n", "a", "\x1b[31m", "\x1b[m"]
    randomizer = random.Random(1815)
    for _ in range(1000):
        text = "".join(randomizer.choices(pieces, k=randomizer.randrange(24)))
        plain, lines = shown_without_a_pager(text)
        assert not {"\x1b", "\x9b"} & set(plain), repr(text)
        assert "\n".join("".join(char for _, char in line) for line in lines) == plain, repr(text)
        written = pager_module.writable(text, styled=True)
        assert re.sub("\x1b\\[[0-9;]*m", "", written) in (plain, plain + "\n"), repr(text)


def test_pager_leaves_out_zero_width_markers() -> None:
    """Readline's markers, and what is between them, are for a prompt and never shown."""
    assert shown_by_pager("a\x01\x1b[31m\x02b\nc\x01unfinished\nd") == ("ab\nc", [[("", "a"), ("", "b")], [("", "c")]])


def test_pager_parses_only_the_lines_it_is_asked_for(monkeypatch) -> None:
    """Opening a pager on a long text costs no more than opening one on a short text.

    prompt-toolkit's parser makes a fragment of every character. Parsing 100,000 lines
    before showing any took two seconds and a gigabyte.
    """
    parsed = []

    def counting(value: str) -> ANSI:
        parsed.append(value)
        return ANSI(value)

    monkeypatch.setattr(pager_module, "ANSI", counting)
    text = "\n".join(f"\x1b[32mrow {number}\x1b[0m of output" for number in range(5000))

    assert not output_fits(text, 80, 23, chop=False)
    get_line = line_getter(Pager(text, chop=False))
    assert parsed == []

    # The parser is given one character for each run of them with a style.
    assert get_line(4999) == [("ansigreen", "row 4999"), ("", " of output")]
    assert get_line(4999) is get_line(4999)
    assert parsed == ["\x1b[32mx\x1b[0mx"]


def count_kept_sequences(monkeypatch, read: list[int]) -> None:
    """Add how much is read of a text to a list each time the sequences which are in effect after it are looked for."""
    sequences = pager_module._SGR_OR_COLOR_RE

    class Sequences:
        @staticmethod
        def finditer(text: str, start: int, stop: int) -> Iterator[re.Match[str]]:
            read.append(stop - start)
            return sequences.finditer(text, start, stop)

    monkeypatch.setattr(pager_module, "_SGR_OR_COLOR_RE", Sequences)


def test_pager_reads_the_text_before_a_line_once_to_find_the_style_it_starts_in(monkeypatch) -> None:
    """A style is in effect until the text is reset to none, which a text with one styled heading never is again.

    Every line then starts in whatever the heading left, and finding that out by reading back to the heading
    for each line as it is shown made scrolling through the text cost the square of its length.
    """
    read = []
    sequences = pager_module._SGR_RE

    class Text(str):
        __slots__ = ()

        def rfind(self, *args) -> int:
            read.append(args[2] - args[1])
            return super().rfind(*args)

    class Sequences:
        @staticmethod
        def findall(text: str, start: int, stop: int) -> list[str]:
            read.append(stop - start)
            return sequences.findall(text, start, stop)

    stride = 4096
    monkeypatch.setattr(pager_module, "_STYLE_STRIDE", stride)
    count = 20_000
    styled = Text("\x1b[1mheading\x1b[0m \x1b[4m\n" + "\n".join(f"line {number} of plain output" for number in range(count)))
    view = pager_module._StyledText(styled)
    monkeypatch.setattr(pager_module, "_SGR_RE", Sequences)
    count_kept_sequences(monkeypatch, read)

    # The last screen of the text, then the one before it, and then one from the middle.
    for first in (count - 22, count - 44, count // 2):
        for number in range(first, first + 22):
            line = f"line {number - 1} of plain output"
            assert view.fragments(number, 0, len(line)) == [("underline", line)]
    # The text is read once, in each of the three ways it is looked through for a style. After that no more
    # of it is read for a line than is between two of the lines which a style is kept for.
    assert sum(read) < 3 * (len(styled) + 3 * 22 * stride)


def test_pager_parses_only_the_last_of_the_colors_before_a_part_of_a_line(monkeypatch) -> None:
    """A line in all the colors of a gradient, and never reset, took as long to parse as it is.

    With a screen of lines of 50,000 characters, the first jump to near their end took half a second.
    """
    parsed = []

    def counting(value: str) -> ANSI:
        parsed.append(len(value))
        return ANSI(value)

    monkeypatch.setattr(pager_module, "ANSI", counting)
    count = 10_000
    colors = [f"{number % 256};{number // 256};7" for number in range(count)]
    # The text is in one gradient and what is behind it in another. Other styles are kept as they are set and unset.
    styled = "\x1b[1m\x1b[4m" + "".join(f"\x1b[38;2;{color}m\x1b[48;2;7;{color[:-2]}mab\x1b[24m" for color in colors)
    view = pager_module._StyledText(styled)
    red, green = (count - 1) % 256, (count - 1) // 256
    expected = f"#{red:02x}{green:02x}07 bg:#07{red:02x}{green:02x} bold"
    assert view.fragments(0, 2 * count - 2, 2 * count) == [(expected, "ab")]
    assert sum(parsed) < len(styled) / 4


@pytest.mark.parametrize("limit", [pager_module._STYLE_LIMIT, 1], ids=["sequences kept", "long ones made one"])
def test_pager_leaves_out_a_color_which_there_is_none_of(monkeypatch, limit) -> None:
    """A part of a color goes up to 255. prompt-toolkit's parser makes a color of any which a window cannot draw."""
    monkeypatch.setattr(pager_module, "_STYLE_LIMIT", limit)
    text = "\x1b[1;38;2;300;0;0;48;2;1;2;3ma\nb\x1b[0m\n\x1b[4;38;2;1;2;3;48;2;0;9999;256mc\nd"
    assert shown_by_pager(text)[1] == [
        [("bg:#010203 bold", "a")],
        [("bg:#010203 bold", "b")],
        [("#010203 underline", "c")],
        [("#010203 underline", "d")],
    ]


def test_pager_draws_text_in_a_color_which_there_is_none_of(toolbar_app) -> None:
    app, pipe, _ = toolbar_app

    def script(keys) -> None:
        keys.press("G")
        assert keys.shown()[-1] == "row"

    drive_pager(app, pipe, "\n".join(["\x1b[38;2;300;0;0mrow\x1b[0m"] * 60), chop=False, script=script)


@pytest.mark.parametrize("reset", ["\x1b[0m", ""], ids=["styles reset", "styles never reset"])
def test_pager_reads_the_styles_before_a_part_of_a_line_once(monkeypatch, reset) -> None:
    """A line with a style for every few characters was read from its start for each part of it which is shown.

    It took a seventh of a second to scroll a screen of lines of 50,000 characters sideways, near their end.
    """
    read = []
    sequences = pager_module._SGR_RE

    class Sequences:
        @staticmethod
        def search(text: str, start: int = 0) -> re.Match[str] | None:
            found = sequences.search(text, start)
            read.append((found.end() if found else len(text)) - start)
            return found

        @staticmethod
        def match(text: str, start: int) -> re.Match[str] | None:
            found = sequences.match(text, start)
            read.append(found.end() - start)
            return found

        @staticmethod
        def findall(text: str, start: int, stop: int) -> list[str]:
            read.append(stop - start)
            return sequences.findall(text, start, stop)

    def counting(value: str) -> ANSI:
        read.append(len(value))
        return ANSI(value)

    count = 10_000
    styled = "\x1b[1m" * (not reset) + "".join(f"\x1b[3{number % 8}m{number:04d}{reset}" for number in range(count))
    view = pager_module._StyledText(styled)
    monkeypatch.setattr(pager_module, "_SGR_RE", Sequences)
    monkeypatch.setattr(pager_module, "ANSI", counting)
    count_kept_sequences(monkeypatch, read)

    def shown(first: int) -> str:
        fragments = view.fragments(0, 4 * first, 4 * (first + 20))
        colors = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "gray"]
        bold = "" if reset else " bold"
        assert fragments == [(f"ansi{colors[number % 8]}{bold}", f"{number:04d}") for number in range(first, first + 20)]

    shown(count - 20)
    # Each way to look through the text for a style reads it once.
    assert sum(read) < 5 * len(styled)
    read.clear()
    for first in range(count - 30, count - 130, -10):
        shown(first)
    assert sum(read) < 10 * 10 * 1024


@pytest.mark.parametrize("limit", [pager_module._STYLE_LIMIT, 12], ids=["sequences kept", "long ones made one"])
def test_pager_finds_the_style_a_line_starts_in_from_the_nearest_line_it_is_known_for(monkeypatch, limit) -> None:
    """The lines a style is kept for are far apart, which no text made up for a test is long enough to show."""
    monkeypatch.setattr(pager_module, "_STYLE_STRIDE", 8)
    monkeypatch.setattr(pager_module, "_STYLE_LIMIT", limit)
    # And so are the places in a line.
    monkeypatch.setattr(pager_module, "_STYLED_STRIDE", 8)
    whole = ["\x1b[31m", "\x1b[1m", "\x1b[4;32m", "\x1b[39m", "\x1b[22m", "\x1b[0m", "\x1b[m", "\x1b[0;33m"]
    # Each other style and color there is, and colors which are cut short.
    whole += ["\x1b[2;3;5;7;8;9m", "\x1b[27;29;49m", "\x1b[95;104m", "\x1b[38;5;196m", "\x1b[48;2;1;20;255m"]
    whole += ["\x1b[48;5;3;1m", "\x1b[38;5m", "\x1b[38;2;1m", "\x1b[38;5;999m"]
    randomizer = random.Random(1814)
    for _ in range(60):
        text = "".join(randomizer.choices([*whole, "a", "b ", "\n", "\n"], k=randomizer.randrange(120)))
        expected = parsed_whole(text)[1]
        styled = pager_module._StyledText(pager_module._styled_and_plain(text)[0])
        count = len(expected)
        # In no order, and more than once, as a reader who jumps about the text asks for them.
        numbers = randomizer.choices(range(count), k=3 * count)
        for number in numbers:
            # A part of it, which it takes no more than a place before to find the style of, and then all of it.
            length = len(expected[number])
            start, stop = sorted(randomizer.choices(range(length + 1), k=2))
            part = styled.fragments(number, start, stop)
            assert by_character(part) == expected[number][start:stop], (repr(text), number, start, stop)
            assert by_character(styled.fragments(number, 0, length)) == expected[number], (repr(text), number)


@pytest.mark.parametrize("chop", [False, True])
def test_output_fits_measures_only_text_short_enough_to_fit(monkeypatch, chop) -> None:
    """Text with more lines than rows cannot fit, however narrow, so none of it is measured."""
    monkeypatch.setattr(pager_module, "_width", mock.Mock(side_effect=AssertionError("measured")))
    monkeypatch.setattr(pager_module, "_row_starts", mock.Mock(side_effect=AssertionError("measured")))

    assert not output_fits("\x1b[31mrow\x1b[0m\n" * 24, 80, 23, chop=chop)
    assert not output_fits("", 80, 0, chop=chop)


@pytest.mark.parametrize("chop", [False, True])
def test_output_fits_measures_control_characters_as_they_are_shown(chop) -> None:
    """A control character takes no column, but the two or four others which are shown in place of it do."""
    text = "\x00" * 50 + "TARGET\n"
    assert get_cwidth(pager_module.writable(text, styled=True).rstrip("\n")) == 106
    assert not output_fits(text, 105, 1, chop=chop)
    assert output_fits(text, 106, 1, chop=chop)


def test_output_fits_counts_the_rows_wide_characters_wrap_onto() -> None:
    """A character two columns wide which does not fit at the end of a row goes to the next one."""
    # Seventy-nine of them are 158 columns, which is twice 79. A row of 79 columns has room for 39 of them, though.
    text = "\u754c" * 79 + "\n"
    assert not output_fits(text, 79, 2, chop=False)
    assert output_fits(text, 79, 3, chop=False)
    assert output_fits(text, 80, 2, chop=False)
    # One which would begin in the last column leaves it empty.
    assert not output_fits("x" + "\u754c" * 2 + "\n", 4, 1, chop=False)
    assert output_fits("x" + "\u754c" * 2 + "\n", 5, 1, chop=False)


@pytest.mark.parametrize("chop", [False, True])
@pytest.mark.parametrize("emoji", ["\u2764\ufe0f", "1\ufe0f\u20e3"], ids=["heart", "keycap"])
def test_output_fits_leaves_room_for_an_emoji_which_a_terminal_can_draw_wider(chop, emoji) -> None:
    """Some terminals draw a character on two columns if the one which asks for an emoji follows it, others on one.

    What fits is wrapped by the terminal and not by a pager, so it has to fit in either.
    """
    text = "x" * 78 + emoji + "z\n"
    assert pager_module._width(text.rstrip("\n")) == 80
    assert not output_fits(text, 80, 1, chop=chop)
    assert output_fits(text, 81, 1, chop=chop)
    # One which takes two columns by itself takes no more for being asked for.
    assert output_fits("x" * 78 + "\u231a\ufe0f\n", 80, 1, chop=chop)


def test_output_fits_counts_the_rows_emoji_can_wrap_onto() -> None:
    """Nor does a row end in the middle of an emoji which a terminal draws on two columns."""
    text = "\u2764\ufe0f" * 4 + "\n"
    assert not output_fits(text, 5, 1, chop=False)
    assert output_fits(text, 5, 2, chop=False)
    assert not output_fits(text, 3, 3, chop=False)
    assert output_fits(text, 3, 4, chop=False)


@pytest.mark.parametrize(
    ("text", "width", "starts"),
    [
        pytest.param("", 5, [0], id="nothing"),
        pytest.param("abcde", 5, [0], id="as wide as the window"),
        pytest.param("abcdef", 5, [0, 5], id="a column wider"),
        pytest.param("a\u754c\u754c\u754c", 5, [0, 3], id="a wide character which would begin in the last column"),
        pytest.param("e\u0301" * 6, 5, [0, 10], id="combining characters take no column"),
        pytest.param("a\tb\x00c", 3, [0, 2, 4], id="control characters are drawn as two characters"),
        pytest.param("abc", 0, [0, 1, 2], id="a window with no columns"),
    ],
)
def test_row_starts(text, width, starts) -> None:
    """A line wraps where the next character does not fit in what is left of the row."""
    assert list(pager_module._row_starts(text, width)) == starts


@pytest.mark.parametrize("chop", [False, True])
def test_output_fits_gives_a_first_line_which_may_continue_another_a_row_to_wrap_onto(chop) -> None:
    """Whatever column earlier output left the cursor in, a first line which begins there takes one row more at most."""
    assert output_fits("abc\nd", 10, 2, chop=chop)
    assert not output_fits("abc\nd", 10, 2, chop=chop, may_continue_a_line=True)
    assert output_fits("abc\nd", 10, 3, chop=chop, may_continue_a_line=True)
    # An empty first line, styled or not, continues nothing on the row it would begin on.
    assert output_fits("\x1b[1m\x1b[0m\nd", 10, 2, chop=chop, may_continue_a_line=True)


def test_output_fits_counts_a_row_for_each_line_the_pager_shows_on_one() -> None:
    """Text rendered for the columns the pager shows takes as many rows written to the terminal as in the pager."""
    lines = ["x" * text_columns(80)] * 5
    assert output_fits("\n".join(lines) + "\n", 80, 5, chop=False)
    assert output_fits("\n".join(lines) + "\n", 80, 5, chop=True)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_long_line_navigation_resize_and_typeahead(toolbar_app, chop) -> None:
    app, pipe, _ = toolbar_app
    app.main_session.bottom_toolbar = "STATUS ONE\nSTATUS TWO"
    # Input and the explicit resize invalidate the display; no periodic redraw is needed.
    app.main_session.app.refresh_interval = None
    entered, scrolled, resized, returned = (threading.Event() for _ in range(4))

    def observe(ui):
        if not ui.full_screen:
            return
        # Check the rendered frame, not the stream of incremental terminal
        # writes, to verify both toolbar rows survive navigation and resizing.
        screen = ui.renderer._last_screen
        # Use the size this frame was drawn at. The terminal may have been resized since,
        # and an error raised here stops the display.
        size = ui.renderer._last_size
        bottom = "".join(screen.data_buffer[size.rows - 1][x].char for x in range(size.columns))
        assert bottom.startswith("STATUS TWO")
        entered.set()
        if ui.current_buffer.cursor_position > 0:
            scrolled.set()
        if size.columns == 60:
            resized.set()

    def interact():
        try:
            assert wait_for_pager(entered, returned.is_set)
            send_keys(app, pipe, "\x1b[C" if chop else " ")
            assert scrolled.wait(2)
            app.main_session.output.size = Size(rows=20, columns=60)
            app.main_session.app.invalidate()
            assert resized.wait(2)
        finally:
            send_keys(app, pipe, "qnext\n")

    app.main_session.app.after_render += observe
    with ThreadPoolExecutor() as executor:
        interaction = executor.submit(interact)
        try:
            with app._command_toolbar_context():
                # Thirty rows at 80 columns: still taller than the initial 24-row
                # terminal, and longer after the resize, without rendering 100 rows.
                app._command_toolbar.page("界" * 1200, chop=chop)
        finally:
            returned.set()
        interaction.result(timeout=2)
    assert app._read_raw_input("Next: ", app.main_session) == "next"


def send_keys(app, pipe, text) -> None:
    """Send text to the pipe input from the thread that runs the prompt-toolkit application.

    A Windows pipe input parses the text in the caller's thread, while the application
    flushes that same parser from its event loop once ttimeoutlen has passed. The parser
    is a generator, so the two overlapping raise "generator already executing", which a
    free-threaded interpreter makes likely. A POSIX pipe input is read by the loop itself.
    """
    loop = app.main_session.app.loop
    if loop is not None:
        try:
            loop.call_soon_threadsafe(pipe.send_text, text)
        except RuntimeError:
            # The application finished and closed its loop in the meantime.
            pass
        else:
            return
    pipe.send_text(text)


def wait_while_running(wait, seconds: float = 5) -> bool:
    """Wait for what another thread of this process does, for as long as the process has run for some seconds.

    A machine can stop a process for seconds at a time, as a busy CI runner does, and every thread of it
    with it. Counted by the clock, a wait is then over with the thing it was for not yet done, though
    that takes no time at all once the process goes on. So the time is counted in short waits, and a
    stop costs no more than one of them.

    :param wait: an Event's wait(), or any other which takes how long to wait and returns whether to stop waiting
    :param seconds: how long to wait
    :return: what the last wait returned
    """
    waited = 0.0
    while waited < seconds:
        started = time.monotonic()
        if wait(0.1):
            return True
        waited += min(0.1, time.monotonic() - started)
    return False


def wait_for_pager(opened: threading.Event, returned: Callable[[], bool]) -> bool:
    """Wait for the built-in pager to open, for as long as the call which opens it has not returned.

    A busy machine can take seconds to draw the pager's first frame, so no time is set. A key which is to close
    the pager, sent before it opens, goes to what reads keys until then, and the pager waits for one which never
    comes. A call which returns without opening the pager ends the wait.

    :param opened: set once the pager is shown
    :param returned: whether the call which opens the pager has returned
    :return: whether the pager opened
    """
    while not opened.wait(0.05):
        if returned():
            return opened.is_set()
    return True


class PagerKeys:
    """Send keys to the built-in pager and wait for the frame that reflects them."""

    def __init__(self, app, pipe, pager) -> None:
        self.app = app
        self.pipe = pipe
        self.pager = pager
        self.presses = 0
        self.states = []
        # The size of the terminal which the last frame was drawn for.
        self.size = None
        self.updated = threading.Condition()
        ui = app.main_session.app
        ui.key_processor.after_key_press += self._count
        ui.after_render += self._record

    def _count(self, _) -> None:
        with self.updated:
            self.presses += 1

    def _record(self, ui) -> None:
        # Read the pager's own buffer, not the focused one, which is the search field
        # while a search is being typed. Read it after rendering, because
        # prompt-toolkit settles the window's scroll offsets while it draws.
        with self.updated:
            window = self.pager.text.window
            self.size = ui.renderer._last_size
            self.states.append(
                (
                    self.presses,
                    self.pager.text.buffer.document.cursor_position_row,
                    self.pager._control.first_column,
                    (window.vertical_scroll, self.pager._control.first_row),
                )
            )
            self.updated.notify_all()

    def shown(self) -> list[str]:
        """Return the rows of the pager's window as the last frame drew them, without the space after their text.

        They are read on the display's own thread, which is between two frames then. The renderer forgets its last
        screen while it draws another after the terminal's size has changed, and prompt-toolkit looks for such a
        change by itself twice a second, so a frame can be in progress whenever this is called after a resize.
        """
        ui = self.app.main_session.app

        async def read() -> list[str]:
            renderer = ui.renderer
            screen, columns = renderer._last_screen, renderer._last_size.columns
            height = self.pager.text.window.render_info.window_height
            return [
                "".join(screen.data_buffer[row][column].char for column in range(columns)).rstrip() for row in range(height)
            ]

        return asyncio.run_coroutine_threadsafe(read(), ui.loop).result(timeout=10)

    def press(self, keys, row=None, column=0, *, top=None) -> None:
        """Send keys and wait for a drawn frame that shows the expected position.

        :param row: the line the hidden cursor is on, which is where a search starts from
        :param column: how far the frame is scrolled to the right
        :param top: the first line shown, or that line and how many of its rows are above the
                    window when the line is taller than the window
        """
        wanted = (row, column, (top, 0) if isinstance(top, int) else top)
        with self.updated:
            handled = self.presses
        send_keys(self.app, self.pipe, keys)
        index = 0

        def drawn(seconds: float) -> bool:
            """Read the frames drawn since the last one read, and wait for another if none of them is the one."""
            nonlocal index
            while index < len(self.states):
                presses, *position = self.states[index]
                index += 1
                if presses > handled and all(want in (None, saw) for want, saw in zip(wanted, position, strict=True)):
                    return True
            self.updated.wait(seconds)
            return False

        with self.updated:
            # The frames are read once more after the last wait, which a frame can end as well as the time can.
            found = wait_while_running(drawn) or drawn(0)
            assert found, f"pager ignored {keys!r}: wanted {wanted}, saw {self.states[-3:]}"


def drive_pager(app, pipe, text, *, chop, script) -> None:
    """Page text and run script against its keys while the pager is displayed."""
    created = []
    entered, returned = threading.Event(), threading.Event()

    def make_pager(*args, **kwargs):
        pager = Pager(*args, **kwargs)
        created.append(pager)
        return pager

    def observe(ui):
        if created and ui.full_screen and ui.layout.current_buffer is created[0].text.buffer:
            entered.set()

    def interact():
        try:
            assert wait_for_pager(entered, returned.is_set)
            script(PagerKeys(app, pipe, created[0]))
        except BaseException:
            # A search which was still being typed would take the key which closes the pager as more to look for.
            send_keys(app, pipe, "\x03")
            raise
        finally:
            send_keys(app, pipe, "q")

    app.main_session.app.after_render += observe
    with mock.patch("cmd2.command_toolbar.Pager", side_effect=make_pager), ThreadPoolExecutor() as executor:
        interaction = executor.submit(interact)
        try:
            with app._command_toolbar_context():
                app._command_toolbar.page(text, chop=chop)
        finally:
            returned.set()
        interaction.result(timeout=10)
    assert get_typeahead(pipe) == []


@pytest.mark.parametrize("chop", [False, True])
def test_pager_shows_a_line_of_its_text_columns_on_one_row(toolbar_app, chop) -> None:
    """A line one column narrower than the window is shown whole, on a row, wherever the text is scrolled to.

    prompt-toolkit ends every line of a buffer with a space, as a place for the cursor after it. A line as
    wide as the window wraps for that space alone, which leaves an empty row under it. Chopped, it is cut
    off after its last column instead, and scrolls a column sideways once the cursor is at its end.
    """
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    lines = ["x" * text_columns(columns)] * 100
    assert text_columns(columns) == columns - 1

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        assert info.window_width == columns
        assert {info.get_height_for_line(number) for number in range(len(lines))} == {1}
        # The end of the text is the end of its last line.
        keys.press("G", row=99, column=0, top=len(lines) - info.window_height)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


def test_text_columns_leaves_a_column_in_the_narrowest_window() -> None:
    assert [text_columns(columns) for columns in (0, 1, 2)] == [1, 1, 1]


def test_pager_vertical_scrolling_keeps_horizontal_position(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    # Wide rows are what chopped output is for. Scrolling right to read a column and
    # then moving down a row must not throw that column away.
    text = "\n".join(f"row {index:03d} " + "col " * 40 for index in range(100))

    def script(keys) -> None:
        keys.press("\x1b[C", row=0, column=40)
        keys.press("j", row=1, column=40)
        keys.press("k", row=0, column=40)

    drive_pager(app, pipe, text, chop=True, script=script)


def test_pager_vertical_scrolling_keeps_a_horizontal_position_inside_a_wide_character(toolbar_app) -> None:
    """The column scrolled to is kept, though the hidden cursor can only be put after a character which it is inside.

    Rows whose wide characters begin on odd columns alternate with rows whose begin on even ones. So
    whichever column is scrolled to, a character of the rows of one kind has a half on each side of it.
    """
    app, pipe, _ = toolbar_app
    wide = "\u754c"
    lines = [("" if index % 2 == 0 else "a") + wide * 60 for index in range(60)]

    def script(keys) -> None:
        keys.press("\x1b[C", top=0, column=40)
        for top in range(1, 7):
            keys.press("j", top=top, column=40)
            # The half of a character which is left of the window is not drawn, nor is its other half.
            assert keys.shown()[0].startswith(wide if top % 2 == 0 else " " + wide)
        for top in range(5, -1, -1):
            keys.press("k", top=top, column=40)
        keys.press("\x1b[C", top=0, column=80)
        keys.press("\x1b[D", top=0, column=40)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_draws_no_half_of_a_wide_character_at_the_right_edge(toolbar_app) -> None:
    """Half a character cannot be drawn, and terminals differ in what they do with one sent to their last column.

    iTerm2 draws it over the character before it, and xterm and tmux leave what an earlier frame drew there.
    """
    app, pipe, _ = toolbar_app
    wide = "\u754c"
    # The last one has a mark on the character which still fits.
    lines = ["a" + wide * 60, wide * 60, "a" * 79 + wide, "a" * 78 + "e\u0301" + wide] * 20

    def script(keys) -> None:
        keys.press("j", top=1)
        assert keys.shown()[:4] == [wide * 39 + " >", "a" * 79 + ">", "a" * 78 + "e\u0301>", "a" + wide * 39 + ">"]
        keys.press("k", top=0)
        assert keys.shown()[:4] == ["a" + wide * 39 + ">", wide * 39 + " >", "a" * 79 + ">", "a" * 78 + "e\u0301>"]
        # Both sides of the window are then inside a character of the first row, and neither half is drawn.
        keys.press("\x1b[C", top=0, column=40)
        assert keys.shown()[:2] == [" " + wide * 39 + ">", wide * 40]

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_navigation_keys(toolbar_app, chop) -> None:
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    lines[3] = ""  # A line with no columns for a scroll target to be clamped against.

    def script(keys) -> None:
        keys.press("\x1b[B", row=1)  # Down arrow.
        keys.press("\x1b[A", row=0)  # Up arrow.
        page_rows = keys.pager.text.window.render_info.window_height - 1
        keys.press("\x1b[6~", row=page_rows)  # Page Down.
        keys.press("\x1b[5~", row=0)  # Page Up.
        keys.press("\r", row=1)
        keys.press("\x1b[A", row=0)
        keys.press("\n", row=1)  # Enter, from a terminal which sends a line feed for it.
        keys.press("\x1b[A", row=0)
        keys.press("j", row=1)
        keys.press("j", row=2)
        keys.press("j", row=3)  # Land on the empty line.
        keys.press("k", row=2)  # Moving up off it re-enters the line above.
        keys.press("G", row=99)
        keys.press("g", row=0)
        keys.press("/row 05\n", row=50)
        keys.press("n", row=51)
        keys.press("N", row=50)
        keys.press("?row 01\n", row=19)
        keys.press("x", row=19)  # Unbound keys are swallowed, not queued for the prompt.
        # Horizontal scrolling applies only to chopped output, and stops at the
        # end of a line shorter than the requested column.
        keys.press("\x1b[C", row=19, column=len("row 019") if chop else 0)
        keys.press("\x1b[D", row=19, column=0)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_scrolls_what_is_shown_after_a_jump_to_the_end(toolbar_app, chop) -> None:
    """The end of the text is shown with its last line at the bottom of the window, not at the top.

    Scrolling back from there has to move what is shown at the first key, and not only once
    a cursor nobody can see has been walked up the window.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        end = len(lines) - height
        keys.press("G", row=299, top=end)
        keys.press("k", top=end - 1)
        keys.press("j", top=end)
        keys.press("b", top=end - (height - 1))
        keys.press("u", top=end - (height - 1) - max(1, (height - 1) // 2))
        # Paging forward stops at the end, and does not count the pages which were not there
        # to be shown. So one page back from the end is one page back.
        keys.press("g", top=0)
        for _ in range(len(lines) // (height - 1) + 3):
            keys.press(" ")
        keys.press(" ", top=end)
        keys.press("b", top=end - (height - 1))

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_scrolls_what_is_shown_after_a_search(toolbar_app, chop) -> None:
    """A match found below the window is shown on its last row, and the next page starts there."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        found = 150 - (height - 1)
        keys.press("/row 150\n", row=150, top=found)
        keys.press("j", top=found + 1)
        keys.press("k", top=found)
        # No row between the match and the next page is skipped.
        keys.press(" ", top=150)
        keys.press("/row 20\n", row=200, top=200 - (height - 1))
        keys.press("n", row=201, top=201 - (height - 1))
        keys.press("b", top=201 - 2 * (height - 1))

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_scrolls_from_a_jump_which_no_frame_has_shown_yet(toolbar_app, chop) -> None:
    """Keys which arrive together are all handled before the next frame is drawn.

    The window does not know where a jump or a search took the text until it draws that. A key
    which scrolls right after one has to go by where the cursor went, and must not put back what
    the window showed before.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        end = len(lines) - height
        # A jump to the end of wrapped text shows the last row of it at the bottom of the window, and a row is
        # counted back from there. Chopped lines are counted from the one the cursor went to, which leaves the
        # window where the jump took it: the row above the last one is at its bottom only with the last one shown.
        keys.press("Gk", row=end if chop else end - 1, top=end if chop else end - 1)
        keys.press("gj", top=1)
        keys.press("/row 15\nj", top=151)
        # The next match is the one in row 151, which begins the first line shown.
        keys.press("nj", top=152)
        keys.press("gjj", top=2)
        # Leaving a search goes back to where it started from, whatever it showed while it was typed.
        keys.press("/row 250", row=2, top=250 - (height - 1))
        keys.press("\x03j", top=3)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_next_match_is_looked_for_from_the_last_one_while_it_is_shown(toolbar_app, chop) -> None:
    """Reading around a match by scrolling does not lose the place the next one is looked for from.

    Scrolling moves the hidden cursor, which is where a search starts. Once the last match has
    left the window, the next one is looked for from the edge of the window it left by.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]
    lines[100] = "needle one"
    lines[110] = "needle two"
    lines[200] = "needle three"

    def script(keys) -> None:
        page = keys.pager.text.window.render_info.window_height - 1
        keys.press("/needle\n", row=100, top=100 - page)
        keys.press("j", top=101 - page)
        keys.press("n", row=110, top=110 - page)
        # One row up takes the second match out of the window by the bottom of it. The one before
        # it is the first match, which is shown and so needs no scrolling.
        keys.press("k", top=109 - page)
        keys.press("N", row=100, top=109 - page)
        keys.press("j", top=110 - page)
        keys.press("j", top=111 - page)
        keys.press("n", row=110, top=111 - page)
        # A page down takes it out by the top.
        keys.press(" ", top=111)
        keys.press("n", row=200, top=200 - page)
        keys.press("b", top=200 - 2 * page)
        keys.press("N", row=110, top=110)
        keys.press("b", top=110 - page)
        keys.press("b", top=110 - 2 * page)
        keys.press("n", row=100, top=100 - page)
        # Two pages down take the first match out by the top, and the second one with it.
        keys.press(" ", top=100)
        keys.press(" ", top=100 + page)
        keys.press("n", row=200, top=200 - page)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_next_match_is_looked_for_from_a_match_at_the_top_of_the_window(toolbar_app, chop) -> None:
    """A match can begin the first line shown, which is where scrolling leaves the hidden cursor.

    Finding it then moves the cursor nowhere. The match before it is still not where the next one is looked for from.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]
    lines[100] = "needle one"
    lines[110] = "needle two"
    lines[200] = "needle three"

    def script(keys) -> None:
        page = keys.pager.text.window.render_info.window_height - 1
        keys.press("/needle\n", row=100, top=100 - page)
        keys.press(" ", top=100)
        for top in range(101, 111):
            keys.press("j", top=top)
        keys.press("n", row=110, top=110)
        keys.press("n", row=200, top=200 - page)
        # The same with a search which is typed again.
        keys.press("g", top=0)
        keys.press("/needle\n", row=100, top=100 - page)
        keys.press(" ", top=100)
        for top in range(101, 111):
            keys.press("j", top=top)
        keys.press("/needle\n", row=110, top=110)
        keys.press("n", row=200, top=200 - page)
        # And with a jump to the start, where the cursor was scrolled back to already.
        keys.press("g", top=0)
        keys.press("/row 005\n", row=5, top=0)
        keys.press("j", top=1)
        keys.press("k", row=0, top=0)
        keys.press("g", row=0, top=0)
        keys.press("n", row=5, top=0)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_next_match_is_counted_from_one_found_where_scrolling_left_the_cursor(toolbar_app, chop) -> None:
    """A match which begins the first line shown is where the hidden cursor is already, and is the last match all the same.

    Whether a search or a jump has moved the cursor since it was scrolled cannot be told from where the cursor is.
    """
    app, pipe, _ = toolbar_app
    lines = [f"ERROR {index:03d}" for index in range(100)]

    def script(keys) -> None:
        page = keys.pager.text.window.render_info.window_height - 1
        keys.press("/ERROR\n", row=0, top=0)
        keys.press(" ", top=page)
        keys.press("n", row=page, top=page)
        # A row down takes that match out of the window, and the next one is on the line which is now the first.
        keys.press("j", top=page + 1)
        keys.press("n", row=page + 1, top=page + 1)
        # The same with a search which is typed again.
        keys.press("j", top=page + 2)
        keys.press("/ERROR\n", row=page + 2, top=page + 2)
        keys.press("j", top=page + 3)
        keys.press("n", row=page + 3, top=page + 3)
        # And with a jump to the start, where the cursor was scrolled back to already.
        keys.press("g", row=0, top=0)
        keys.press("j", top=1)
        keys.press("k", row=0, top=0)
        keys.press("g", row=0, top=0)
        keys.press("j", top=1)
        keys.press("n", row=1, top=1)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_next_match_is_looked_for_from_a_window_which_shows_the_end_of_the_text(toolbar_app, chop) -> None:
    """Nothing is under such a window. The only match is above it, where a search which finds none after it starts again."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    lines[10] = "needle"

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        keys.press("/needle\n", row=10, top=0)
        for top in range(height - 1, 100 - height, height - 1):
            keys.press(" ", top=top)
        keys.press(" ", top=100 - height)
        keys.press("n", row=10, top=10)
        keys.press(" ", top=9 + height)
        keys.press("G", top=100 - height)
        keys.press("k", top=99 - height)
        keys.press("j", top=100 - height)
        keys.press("N", row=10, top=10)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


def test_pager_next_match_leaves_the_window_alone_when_there_is_none(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]

    def script(keys) -> None:
        keys.press("/nothing like it\n", row=0, top=0)
        keys.press("j", top=1)
        keys.press("n", top=1)
        keys.press("N", top=1)
        keys.press("j", top=2)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_scrolls_wrapped_lines_after_a_jump_to_the_end(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Every line takes three rows.
    lines = [f"line {index:03d} ".ljust(2 * columns + columns // 2, "x") for index in range(100)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        assert height % 3 == 1
        end = len(lines) - height // 3
        # The window has room for seven lines and a row more, which is the last row of the line above them.
        keys.press("G", row=99, top=(end - 1, 2))
        keys.press("k", top=(end - 1, 1))
        keys.press("j", top=(end - 1, 2))
        # That is as far as the text goes.
        keys.press("j", top=(end - 1, 2))

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_scrolls_a_wrapped_line_which_fits_in_the_window_a_row_at_a_time(toolbar_app) -> None:
    """Every key which scrolls moves what is shown, wrapped lines included, and the window keeps the row it was scrolled to."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Every line takes three rows.
    lines = [f"line {index:03d} ".ljust(2 * columns + columns // 2, "x") for index in range(100)]

    def script(keys) -> None:
        position = lambda: keys.pager.text.buffer.cursor_position  # noqa: E731
        keys.press("j", top=(0, 1))
        assert keys.shown()[0] == lines[0][columns : 2 * columns]
        keys.press("j", top=(0, 2))
        keys.press("j", top=1)
        keys.press("k", top=(0, 2))
        # A click on the line under the one which is shown from a later row is on the character shown there.
        keys.press("\x1b[<0;3;2M", row=1, top=(0, 2))
        assert position() == len(lines[0]) + 1 + 2
        keys.press("j", top=1)
        keys.press("j", top=(1, 1))
        # A search which is given up leaves the window on the row it was on.
        keys.press("/line 050", top=50 - 6)
        keys.press("\x03", top=(1, 1))
        # So does one which finds a match in the window.
        keys.press("/line 003\n", row=3, top=(1, 1))
        keys.press("k", top=1)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize(("forwards", "backwards"), [(" ", "b"), ("d", "u"), ("j", "k")], ids=["pages", "half pages", "rows"])
def test_pager_shows_every_row_of_lines_of_different_heights(toolbar_app, forwards, backwards) -> None:
    """Scrolling through wrapped text, forwards or backwards, passes none of it without showing it.

    The window shows a line taller than it without anything after it. So a key which scrolls
    cannot always move what is shown by exactly the rows it stands for, and whatever it does
    instead must not take the window past text which it has not shown.
    """
    app, pipe, _ = toolbar_app
    # A small window, which takes few keys to scroll through.
    columns, window_height = 12, 6
    # The toolbar has a row, and so have the pager's keys.
    app.main_session.output.size = Size(rows=window_height + 2, columns=columns)
    tall = window_height + 3
    heights = [
        1,
        1,
        1,
        3,
        *[1] * 7,
        2,
        1,
        2,
        2,
        4,
        1,
        3,
        1,
        window_height,
        1,
        2,
        tall,
        2,
        1,
        window_height - 1,
        *[1] * 8,
        3,
        2,
    ]
    lines = [f"line {index:03d}".ljust(columns * (rows - 1) + 9, "x") for index, rows in enumerate(heights)]
    every_row = {(number, row * columns) for number, rows in enumerate(heights) for row in range(rows)}

    def script(keys) -> None:
        buffer = keys.pager.text.buffer
        window = keys.pager.text.window
        info = window.render_info
        assert info.window_height == window_height
        control = keys.pager._control
        assert [len(control.row_starts(number, columns)) for number in range(len(lines))] == heights
        shown = set()

        def see() -> None:
            # The window counts the columns of the first line from the first row it is given of it.
            above = {window.vertical_scroll: control.first_row * columns}
            rows = window.render_info.visible_line_to_row_col.values()
            shown.update((number, column + above.get(number, 0)) for number, column in rows)

        def scroll_as_far_as_it_goes(key) -> None:
            see()
            for _ in range(2 * len(every_row)):
                before = (buffer.cursor_position, window.vertical_scroll, control.first_row)
                keys.press(key)
                see()
                if (buffer.cursor_position, window.vertical_scroll, control.first_row) == before:
                    return
            raise AssertionError(f"{key!r} never came to an end of the text")

        scroll_as_far_as_it_goes(forwards)
        assert sorted(every_row - shown) == []
        keys.press("G", row=len(lines) - 1)
        shown.clear()
        scroll_as_far_as_it_goes(backwards)
        assert sorted(every_row - shown) == []

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_counts_a_page_from_the_row_at_the_top_of_the_window(toolbar_app) -> None:
    """A page starts with the last row of the page before it, and a page which ends inside a wrapped line shows it from there."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    lines = [f"before {index:03d}" for index in range(14)]
    lines.append("wrapped ".ljust(columns * 9 + 10, "x"))  # Ten rows.
    lines.extend(f"after {index:03d}" for index in range(60))

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        assert height == 22
        # 21 rows down is the eighth row of the wrapped line, which is shown from that row.
        keys.press(" ", row=14, top=(14, 7))
        # The window shows the last three rows of that line and the 19 lines after it. The last of them
        # starts the next page.
        keys.press(" ", top=14 + 19)
        keys.press("b", top=(14, 7))
        # Rows are scrolled over one at a time, wrapped or not.
        keys.press("j", top=(14, 8))
        keys.press("j", top=(14, 9))
        keys.press("j", top=15)
        keys.press("k", top=(14, 9))
        keys.press(" ", top=14 + 21)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_pages_back_to_a_row_inside_a_wrapped_line(toolbar_app) -> None:
    """A page back which ends inside a wrapped line shows it from the row the page goes back to."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    lines = [f"before {index:03d}" for index in range(30)]
    lines.append("wrapped ".ljust(columns * 9 + 10, "x"))  # Ten rows, as line 30.
    lines.extend(f"after {index:03d}" for index in range(40))

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        assert height == 22
        end = len(lines) - height
        keys.press("G", top=end)
        # 21 rows back from line 49 is the eighth row of the wrapped line: 18 lines, and three of its rows.
        assert end == 49
        keys.press("b", top=(30, 7))
        keys.press("k", top=(30, 6))
        keys.press("j", top=(30, 7))
        keys.press("b", top=16)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def rows_of(lines, columns) -> list[str]:
    """Return the rows which lines of characters one column wide take, none of which fills its last row."""
    return [line[start : start + columns] for line in lines for start in range(0, len(line), columns)]


def resize(keys, *, rows, columns) -> None:
    """Give the terminal another size, and wait for the pager to be drawn at it.

    A frame which was begun for the old size can be finished after the new one is set, so the wait is for a frame
    drawn for the new one, and not for the next frame.
    """
    ui = keys.app.main_session.app
    size = Size(rows=rows, columns=columns)

    def drawn(seconds: float) -> bool:
        if keys.size == size:
            return True
        keys.updated.wait(seconds)
        return False

    with keys.updated:
        keys.app.main_session.output.size = size
        ui.invalidate()
        assert wait_while_running(drawn) or drawn(0), f"no frame at {columns} columns by {rows} rows: {keys.states[-3:]}"


def test_pager_stops_scrolling_with_the_end_of_wrapped_text_at_the_bottom_of_the_window(toolbar_app) -> None:
    """No key which scrolls takes the text further than its last row at the bottom of the window, or back from there.

    The window is as far down as it goes with one of the rows inside a wrapped line at its top. A row
    further is in that line still, and the line shown from its first row is further back, not further on.
    """
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Every line takes four rows.
    lines = [f"line {index:03d} ".ljust(3 * columns + columns // 2, "x") for index in range(40)]
    rows = rows_of(lines, columns)

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        assert height == 22
        # 160 rows, 138 of them above the last 22. A page is 21 rows.
        for _ in range(6):
            keys.press(" ")
        keys.press(" ", top=(34, 2))
        assert keys.shown() == rows[-height:]
        for key in ("j", " ", "d", "j"):
            keys.press(key, top=(34, 2))
            assert keys.shown() == rows[-height:]
        keys.press("k", top=(34, 1))
        assert keys.shown() == rows[-height - 1 : -1]
        keys.press("j", top=(34, 2))
        keys.press("j", top=(34, 2))
        assert keys.shown() == rows[-height:]

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_jumps_to_the_end_of_wrapped_text_at_the_bottom_of_the_window(toolbar_app) -> None:
    """A jump to the end shows what scrolling there does: the last row of the text on the last row of the window."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Every line takes four rows, and the window has room for five of them and two rows more.
    lines = [f"line {index:03d} ".ljust(3 * columns + columns // 2, "x") for index in range(40)]
    rows = rows_of(lines, columns)

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        keys.press("G", row=39, top=(34, 2))
        assert keys.shown() == rows[-height:]
        keys.press("j", top=(34, 2))
        assert keys.shown() == rows[-height:]
        keys.press("k", top=(34, 1))
        keys.press("G", row=39, top=(34, 2))
        # A key which scrolls counts from there too when it arrives with the jump, before a frame has shown that.
        keys.press("g", row=0, top=0)
        keys.press("Gk", top=(34, 1))
        assert keys.shown() == rows[-height - 1 : -1]

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize(("back", "rows"), [("k", 1), ("u", 10), ("b", 21)], ids=["row", "half page", "page"])
def test_pager_scrolls_back_onto_a_line_which_fills_its_last_row(toolbar_app, back, rows) -> None:
    """Scrolling back which ends on the row for the space after such a line shows the line from the row before that one.

    That row is never the first shown, since nothing would be seen of the line. The line after it is no place to
    stop either: that is where a row back starts from, and it would go nowhere.
    """
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    lines = [f"before {index:03d}" for index in range(5)]
    lines.append("y" * (2 * columns))
    lines += [f"after {index:03d}" for index in range(60)]

    def script(keys) -> None:
        assert keys.pager.text.window.render_info.window_height == 22
        # The line takes the sixth, seventh and eighth rows of the text. The eighth is empty, and is scrolled over
        # with the seventh.
        for _ in range(rows + 5):
            keys.press("j")
        # As many rows back from here is that empty row.
        keys.press("j", top=rows + 5)
        keys.press(back, top=(5, 1))
        assert keys.shown()[:3] == ["y" * columns, "", "after 000"]
        keys.press("k", top=5)
        keys.press("k", top=4)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_leaves_no_rows_to_spare_under_the_text_in_a_window_made_taller(toolbar_app) -> None:
    """A window which was scrolled to a line near the end of the text, and then has room for more, shows the end at its bottom.

    The line at its top is shown from its first row, so no row would be missing. A window fills the room
    with whole lines all the same, and leaves the rows which no whole line fits in empty.
    """
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Every line takes three rows.
    lines = [f"line {index:03d} ".ljust(2 * columns + columns // 2, "x") for index in range(100)]

    def script(keys) -> None:
        keys.press("G", row=99, top=(92, 2))
        keys.press("k", top=(92, 1))
        keys.press("k", top=92)
        resize(keys, rows=30, columns=columns)
        assert keys.shown() == rows_of(lines, columns)[-28:]
        keys.press("k", top=(90, 1))

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_scrolls_from_whole_lines_which_a_search_left_at_the_end_of_the_text(toolbar_app) -> None:
    """A search which goes to the last line shows whole lines, with the rows which no whole line fits in empty.

    Scrolling on from there changes nothing, and scrolling back fills those rows before it goes further back.
    """
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Every line takes four rows, and the window has room for five of them and two rows more.
    lines = [f"line {index:03d} ".ljust(3 * columns + columns // 2, "x") for index in range(40)]
    rows = rows_of(lines, columns)

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        assert height == 22
        keys.press("/line 039\n", row=39, top=35)
        assert keys.shown() == [*rows[-20:], "", ""]
        for key in ("j", " "):
            keys.press(key, top=35)
            assert keys.shown() == [*rows[-20:], "", ""]
        keys.press("k", top=(34, 2))
        assert keys.shown() == rows[-height:]
        keys.press("k", top=(34, 1))

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_shows_the_end_of_the_text_under_a_line_which_fills_its_last_row(toolbar_app) -> None:
    """A line which fills its last row has one more, for the space which ends it, and that row is never the first shown.

    With room in the window for that row and all the lines after it, the line after it is as far as the text goes.
    The row before would be at the top otherwise, with the last row of the text under the window.
    """
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    lines = [f"before {index:03d}" for index in range(30)]
    lines.append("y" * (2 * columns))
    lines += [f"after {index:03d}" for index in range(21)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        assert height == 22
        keys.press("G", row=51, top=31)
        assert keys.shown() == [*lines[31:], ""]
        keys.press("k", top=(30, 1))
        assert keys.shown() == ["y" * columns, "", *lines[31:-1]]
        for key in ("j", "j", " "):
            keys.press(key, top=31)
            assert keys.shown() == [*lines[31:], ""]
        keys.press("g", row=0, top=0)
        keys.press(" ", top=21)
        keys.press(" ", top=31)
        assert keys.shown() == [*lines[31:], ""]

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_keeps_its_place_in_a_wrapped_line_when_the_window_gets_wider(toolbar_app) -> None:
    """The row at the top of the window is the one with the character which was first there, however many rows the line has."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    assert columns == 80
    # Every line takes six rows of 80 columns, and three of 200.
    lines = [f"line {index:03d} ".ljust(440, "x") for index in range(100)]

    def script(keys) -> None:
        for row in range(1, 6):
            keys.press("j", top=(0, row))
        resize(keys, rows=24, columns=200)
        height = keys.pager.text.window.render_info.window_height
        assert keys.pager._control.first_row == 2
        assert keys.shown() == rows_of(lines, 200)[2 : 2 + height]
        keys.press("j", top=1)
        keys.press("k", top=(0, 2))
        resize(keys, rows=24, columns=80)
        assert keys.pager._control.first_row == 5
        # A search which is given up puts the window back where it was, which was measured for another width.
        keys.press("/line 050", top=50 - 2)
        resize(keys, rows=24, columns=200)
        keys.press("\x03", top=(0, 2))
        assert keys.shown() == rows_of(lines, 200)[2 : 2 + height]

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize(("rows", "columns"), [(30, 80), (24, 120)], ids=["taller", "wider"])
def test_pager_shows_no_line_from_a_later_row_under_the_top_of_a_resized_window(toolbar_app, rows, columns) -> None:
    """A window which comes to have room for more than the rest of the text shows the end of the text at its bottom.

    The line which was at its top, from a row after its first, is then further down, where every row of it belongs.
    """
    app, pipe, _ = toolbar_app
    # Every line takes four rows of 80 columns, and three of 120.
    lines = [f"line {index:03d} ".ljust(300, "x") for index in range(100)]

    def script(keys) -> None:
        keys.press("G", row=99)
        # Three rows up is a row after the second one of a line, which is a row after the first in a wider window too.
        for _ in range(3):
            keys.press("k")
        assert keys.pager._control.first_row > 1
        resize(keys, rows=rows, columns=columns)
        height = keys.pager.text.window.render_info.window_height
        assert height == rows - 2
        assert keys.shown() == rows_of(lines, columns)[-height:]

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize(("key", "pages"), [("b", 1.0), ("u", 0.5)], ids=["a page", "half a page"])
def test_pager_pages_back_to_the_first_row_of_a_tall_line_before_the_line_above_it(toolbar_app, key, pages) -> None:
    """The rows of a line taller than the window which are above the window come before anything above the line.

    Nothing is shown with such a line. So a page back from inside it which goes further than its first row
    stops there, even when the line above is as tall and has the rows to count the rest of the page on.
    """
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    rows = 30
    lines = ["a" * (rows * columns - 1), "b" * (rows * columns - 1)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        last = rows - height
        # Fewer rows of the line are above the window than half a page has.
        assert 0 < last < int((height - 1) * pages)
        keys.press("G", top=(1, last))
        keys.press(key, top=(1, 0))
        assert keys.shown() == ["b" * columns] * height
        # From its first row, the rows before are the last ones of the line above.
        keys.press("b", top=(0, last))
        assert keys.shown()[-1] == "a" * (columns - 1)
        keys.press("b", top=(0, 0))

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_scrolls_a_line_taller_than_the_window_by_what_is_shown(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # The window shows this line and nothing else while any row of it is at the top. Its last
    # row holds only the place for a cursor after the text, so it is 101 rows.
    rows = 101
    lines = ["before", "y" * (columns * (rows - 1)), *(f"after {index:02d}" for index in range(60))]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        # The last row of the line which can be the first one shown.
        last = rows - height
        keys.press("j", top=(1, 0))
        keys.press("j", top=(1, 1))
        keys.press("j", top=(1, 2))
        keys.press("k", top=(1, 1))
        position = 1
        while position + (height - 1) <= last:
            position += height - 1
            keys.press(" ", top=(1, position))
        # A page which would pass the end of the line shows the end of it, so none of it is skipped.
        assert position < last
        keys.press(" ", top=(1, last))
        # The lines after it were not shown yet, so the next page starts with the first of them,
        # and so does the next row.
        keys.press(" ", top=2)
        keys.press("k", top=(1, last))
        keys.press("j", top=2)
        keys.press("b", top=(1, last))
        keys.press("b", top=(1, last - (height - 1)))
        keys.press("G", row=len(lines) - 1, top=len(lines) - height)
        keys.press("b", top=len(lines) - height - (height - 1))
        # A match in the line is shown from the row it is on.
        keys.press("g", top=0)
        keys.press("/y\n", row=1, top=(1, 0))
        keys.press("j", top=(1, 1))

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_scrolls_inside_a_tall_line_after_a_jump_to_its_end(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    rows = 201

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        last = rows - height
        # The end of the text is on the row above the one which only has the place for a cursor.
        keys.press("G", top=(0, last - 1))
        keys.press("k", top=(0, last - 2))
        keys.press("j", top=(0, last - 1))
        keys.press("j", top=(0, last))
        # There is nothing after the line to move on to.
        keys.press("j", top=(0, last))
        keys.press("b", top=(0, last - (height - 1)))

    drive_pager(app, pipe, "z" * (columns * (rows - 1)), chop=False, script=script)


def test_pager_scrolls_a_tall_line_of_wide_characters_by_the_rows_it_is_drawn_on(toolbar_app) -> None:
    """A character two columns wide does not fit in the last column of a row, which is then left empty.

    So a line of them takes more rows than its width divided by the window's, and each row starts
    further back in the line than that many columns.
    """
    app, pipe, _ = toolbar_app
    columns, to_a_row = 79, 39
    app.main_session.output.size = Size(rows=24, columns=columns)
    # Every character is another one, so a row says which row of the line it is.
    chars = [chr(0x4E00 + index) for index in range(2000)]
    rows = 52
    assert divmod(len(chars), to_a_row) == (rows - 1, 11)

    def row(number: int) -> str:
        return "".join(chars[number * to_a_row : (number + 1) * to_a_row])

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        height = info.window_height
        assert info.window_width == columns
        assert len(keys.pager._control.row_starts(0, columns)) == rows
        last = rows - height
        assert keys.shown()[0] == row(0)
        keys.press("j", top=(0, 1))
        assert keys.shown()[0] == row(1)
        keys.press(" ", top=(0, height))
        assert keys.shown() == [row(number) for number in range(height, 2 * height)]
        # The end of the line is its last row, which was past the last one that could be shown.
        keys.press("G", top=(0, last))
        assert keys.shown()[-1] == row(rows - 1) + "END"
        keys.press("k", top=(0, last - 1))
        assert keys.shown()[-1] == row(rows - 2)
        keys.press("g", top=0)
        keys.press(" ", top=(0, height - 1))
        # A page which would pass the end of the line shows the end of it.
        keys.press(" ", top=(0, last))
        assert keys.shown() == [*(row(number) for number in range(last, rows - 1)), row(rows - 1) + "END"]
        keys.press("b", top=(0, last - (height - 1)))
        assert keys.shown()[0] == row(last - (height - 1))

    drive_pager(app, pipe, "".join(chars) + "END", chop=False, script=script)


def test_pager_shows_every_row_of_lines_of_wide_characters_after_a_jump_to_the_end(toolbar_app) -> None:
    """Lines which take a row more than their width divided by the window's are shown to their last row, down to the last."""
    app, pipe, _ = toolbar_app
    columns, to_a_row = 79, 39
    app.main_session.output.size = Size(rows=24, columns=columns)
    # Three rows of 39 characters and one more character. By their width, 236 columns, they would take three rows.
    lines = [chr(0x4E00 + index) * (3 * to_a_row + 1) for index in range(30)]

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        assert {info.get_height_for_line(number) for number in range(len(lines))} == {4}
        assert info.window_height == 22
        rows = [row for line in lines for row in (*[line[:to_a_row]] * 3, line[0])]
        # The window has room for five lines and the last two rows of the line above them.
        top = len(lines) - 6
        keys.press("G", row=29, top=(top, 2))
        assert keys.shown() == rows[-22:]
        keys.press("k", top=(top, 1))
        assert keys.shown() == rows[-23:-1]

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("backwards", [False, True])
def test_pager_shows_a_match_which_begins_a_row_of_a_tall_line(toolbar_app, backwards) -> None:
    """A match is shown wherever it is in a line taller than the window, while it is typed and once it is accepted."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    line = "x" * (30 * columns) + "needle" + "y" * (25 * columns)

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        if backwards:
            # From the end of the line, the match is above the window, and its row becomes the first one shown.
            keys.press("G")
            keys.press("?needl", top=(0, 30))
            assert keys.shown()[0].startswith("needle")
            keys.press("e\n", row=0, top=(0, 30))
            assert keys.shown()[0].startswith("needle")
        else:
            # The window scrolls no further than shows the row the match begins.
            keys.press("/needl", top=(0, 31 - height))
            assert keys.shown()[-1].startswith("needle")
            keys.press("e\n", row=0, top=(0, 31 - height))
            assert keys.shown()[-1].startswith("needle")

    drive_pager(app, pipe, line, chop=False, script=script)


def test_pager_next_match_is_past_the_columns_shown_once_the_last_one_is_scrolled_out_sideways(toolbar_app) -> None:
    """A match on a line which is shown still is not itself shown once the line is scrolled sideways past it."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    found = [0, 10, 1000, 2000]
    line = "".join(
        "needle" if column in found else "." for column in range(2200) if not any(0 < column - at < 6 for at in found)
    )
    assert [column for column in range(len(line)) if line.startswith("needle", column)] == found
    lines = [line, *("filler" for _ in range(60))]

    def script(keys) -> None:
        buffer = keys.pager.text.buffer
        control = keys.pager._control
        keys.press("/needle\n", row=0)
        assert buffer.cursor_position == found[0]
        # Scrolled out to the left, the match is not shown. The next one is the first from the column the window
        # starts at, which is not the one after it, further back than the window is.
        keys.press("\x1b[C", column=columns // 2)
        keys.press("\x1b[C", column=columns)
        keys.press("n", row=0, column=None)
        assert buffer.cursor_position == found[2]
        # Scrolled out to the right, it is the next one itself: the first past the column the window ends at.
        for _ in range(3):
            keys.press("\x1b[D", column=None)
        assert control.first_column + columns <= found[2]
        keys.press("n", row=0, column=None)
        assert buffer.cursor_position == found[2]
        # While it is shown, the next one is counted from it, wherever scrolling sideways has put the cursor.
        keys.press("\x1b[C", column=None)
        assert control.first_column <= found[2] < control.first_column + columns
        assert buffer.cursor_position < found[2]
        keys.press("n", row=0, column=None)
        assert buffer.cursor_position == found[3]

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_next_match_is_past_the_rows_shown_of_a_tall_line(toolbar_app) -> None:
    """A line taller than the window is the only one shown, and no more of it than the window has rows."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Matches on the first row of the line, on its second, and on its hundredth.
    line = "needle".ljust(columns, ".") + "needle".ljust(98 * columns, ".") + "needle".ljust(40 * columns, ".")
    found = [0, columns, 99 * columns]
    assert [column for column in range(len(line)) if line.startswith("needle", column)] == found

    def script(keys) -> None:
        buffer = keys.pager.text.buffer
        height = keys.pager.text.window.render_info.window_height
        keys.press("/needle\n", row=0, top=(0, 0))
        assert buffer.cursor_position == found[0]
        keys.press(" ", top=(0, height - 1))
        keys.press(" ", top=(0, 2 * (height - 1)))
        # Neither of the first two is shown now, and the next match is the first one from the row at the top.
        keys.press("n", row=0, top=(0, 100 - height))
        assert buffer.cursor_position == found[2]
        assert keys.shown()[-1].startswith("needle")
        # Scrolled back from there, it is the next match again: the first one past the last row shown.
        keys.press("b", top=(0, 100 - height - (height - 1)))
        keys.press("n", row=0, top=(0, 100 - height))
        assert buffer.cursor_position == found[2]
        # While its row is shown, the one before it is counted from it.
        keys.press("k", top=(0, 100 - height - 1))
        keys.press("N", row=0, top=(0, 1))
        assert buffer.cursor_position == found[1]

    drive_pager(app, pipe, line, chop=False, script=script)


def test_pager_next_match_is_counted_from_one_on_a_line_which_is_shown_in_part(toolbar_app) -> None:
    """The window shows as many rows of its last line as it has left, and a match on one of them is shown."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    lines = [f"row {index:03d}" for index in range(60)]
    # Two rows, with a match on each.
    lines[21] = "needle".ljust(columns, "x") + "needle"
    lines[40] = "needle again"
    second = len("\n".join(lines[:21])) + 1 + columns

    def script(keys) -> None:
        buffer = keys.pager.text.buffer
        height = keys.pager.text.window.render_info.window_height
        assert height == 22
        keys.press("/needle\n", row=21, top=1)
        # A row up leaves the first row of the line as the last one shown, and its second row under the window.
        keys.press("k", top=0)
        assert keys.shown()[-1].startswith("needle")
        keys.press("n", row=21, top=1)
        assert buffer.cursor_position == second
        # The same again, and now the match which was found last is the one under the window. It is the first
        # one past the edge it left by, and the one before it is the one which is shown.
        keys.press("k", top=0)
        keys.press("n", row=21, top=1)
        assert buffer.cursor_position == second
        # The window then shows all of the line the match is on, as it does for any match.
        keys.press("k", top=0)
        keys.press("N", row=21, top=1)
        assert buffer.cursor_position == second - columns

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_next_match_is_looked_for_from_the_first_row_shown_of_a_tall_line(toolbar_app) -> None:
    """The rows of a line taller than the window which are above it are not shown, whichever line the last match is on."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns
    # Matches on the first row of the tall line and on its sixtieth.
    tall = "needle".ljust(59 * columns, ".") + "needle".ljust(40 * columns, ".")
    lines = ["needle first", tall, "after"]
    start = len(lines[0]) + 1

    def script(keys) -> None:
        buffer = keys.pager.text.buffer
        height = keys.pager.text.window.render_info.window_height
        keys.press("/needle\n", row=0, top=0)
        assert buffer.cursor_position == 0
        keys.press("j", top=(1, 0))
        keys.press(" ", top=(1, height - 1))
        # The last match is above the window, and so is the one which begins the tall line.
        keys.press("n", row=1, top=(1, 60 - height))
        assert buffer.cursor_position == start + 59 * columns
        # A page back puts that match under the window. The one before the last row shown begins the line.
        keys.press("b", top=(1, 60 - height - (height - 1)))
        keys.press("N", row=1, top=(1, 0))
        assert buffer.cursor_position == start

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_horizontal_scrolling_is_not_held_back_by_a_short_line(toolbar_app) -> None:
    """A table is read under its title, and has blank lines in it. Neither is as wide as its rows."""
    app, pipe, _ = toolbar_app
    lines = ["Title", "", *(f"row {index:03d} " + "col " * 60 for index in range(40))]
    lines[8] = ""

    def script(keys) -> None:
        half = keys.pager.text.window.render_info.window_width // 2
        # The first line is a short one, and so is the second.
        keys.press("\x1b[C", top=0, column=half)
        keys.press("\x1b[C", top=0, column=2 * half)
        keys.press("j", top=1, column=2 * half)
        keys.press("\x1b[C", top=1, column=3 * half)
        keys.press("\x1b[D", top=1, column=2 * half)
        keys.press("j", top=2, column=2 * half)
        keys.press("k", top=1, column=2 * half)
        keys.press("k", top=0, column=2 * half)
        # A blank line which comes to the top of the window does not send the rows back to their first column.
        for top in range(1, 10):
            keys.press("j", top=top, column=2 * half)
        keys.press("\x1b[D", top=9, column=half)
        keys.press("\x1b[D", top=9, column=0)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_scrolls_past_short_lines_with_keys_which_arrive_together(toolbar_app) -> None:
    """The hidden cursor is not on the first line shown when that line is a short one.

    A second key handled before the next frame has to go by where the first one scrolled to, which
    the cursor then does not say.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d} " + "col " * 60 for index in range(100)]
    lines[10] = lines[11] = ""

    def script(keys) -> None:
        half = keys.pager.text.window.render_info.window_width // 2
        keys.press("\x1b[C", top=0, column=half)
        for top in range(1, 10):
            keys.press("j", top=top, column=half)
        keys.press("jj", row=12, top=11, column=half)
        keys.press("kk", row=9, top=9, column=half)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_gives_a_window_no_more_of_a_chopped_line_than_it_shows(toolbar_app) -> None:
    """A window reads every character it is given of a line to draw the few which fit in it.

    The ones left of it are read one at a time, each from the start of what is left. A line of 100,000
    characters scrolled to its end took a second to draw, for every frame.
    """
    app, pipe, _ = toolbar_app
    wide = "\u754c"
    # Ten columns to a number, so that what is shown says which columns it is.
    numbered = "".join(f"{number:09d} " for number in range(3000))
    # An accent is drawn with the letter before it, in the last column of a window as in any other.
    accented = "e\u0301"
    lines = [numbered, wide * 15000, "short", accented * 200]
    row_of_accents = accented * 80

    def script(keys) -> None:
        window = keys.pager.text.window
        width = window.render_info.window_width
        assert width == 80

        def given() -> list[str]:
            content = window.render_info.ui_content
            return [fragment_list_to_text(content.get_line(number)) for number in range(len(lines))]

        def shown() -> list[str]:
            return keys.shown()[: len(lines)]

        # Every line ends with a space, as a place for the cursor after it, which is shown when the end of the line is.
        # The last column of one which goes on is for the mark which says so.
        cut_wide = wide * (width // 2 - 1) + " >"
        assert shown() == [numbered[: width - 1] + ">", cut_wide, "short", accented * 79 + ">"]
        assert given() == [numbered[: width - 1] + ">", cut_wide, "short ", accented * 79 + ">"]

        half = width // 2
        keys.press("\x1b[C", top=0, column=half)
        keys.press("\x1b[C", top=0, column=width)
        keys.press("\x1b[C", top=0, column=width + half)
        assert shown() == [numbered[width + half :][: width - 1] + ">", cut_wide, "", row_of_accents]
        # The accent of the last letter left of the window is not one of the characters which take up its columns.
        # A line which ends left of the window is given as a space, for a click on its row to be on.
        assert given() == [numbered[width + half :][: width - 1] + ">", cut_wide, " ", "\u0301" + row_of_accents]

        # A match near the end of the first line is shown by scrolling no further than puts it beside the mark. A
        # wide character of the second line is then half left of the window, which leaves a column empty.
        searched = " 00000299"
        first = numbered.index(searched) + len(searched) + 1 - width
        assert first % 2 == 1
        keys.press(f"/{searched}\n", row=0, top=0, column=first)
        # What is shown of the line keeps its styles: the match is marked, and the character before it is not.
        styles = [style for style, *_ in explode_text_fragments(window.render_info.ui_content.get_line(0))]
        marked = ["search" in style for style in styles[width - len(searched) - 2 : width]]
        assert marked == [False] + [True] * len(searched) + [False]
        keys.press("\x1b[C", top=0, column=first + half)
        keys.press("\x1b[D", top=0, column=first)
        assert shown()[:2] == [numbered[first:][: width - 1] + ">", " " + wide * (width // 2 - 1) + ">"]
        assert given()[:2] == shown()[:2]
        # The end of the widest line shown is as far as there is anything to scroll to.
        for column in range(first + half, len(numbered), half):
            keys.press("\x1b[C", top=0, column=column)
        keys.press("\x1b[C", top=0, column=len(numbered))
        assert shown()[:2] == ["", ""]
        assert given()[:2] == [" ", " "]

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_shows_the_whole_of_a_match_on_a_chopped_line(toolbar_app) -> None:
    """A match right of the window is scrolled to its end, and not only to its first character at the last column."""
    app, pipe, _ = toolbar_app
    wide = "\u754c"
    lines = ["a" * 150 + "needle" + "b" * 50 for _ in range(30)]
    lines[5] = wide * 60 + "xxneedle" + wide * 20
    lines += ["x" * 50 + "y" * 100 + "z" * 50, "c" * 153 + "needle" + "d" * 50]

    def script(keys) -> None:
        width = keys.pager.text.window.render_info.window_width
        # The line goes on after the match, so the last column is for the mark which says so.
        column = 157 - width
        # While it is typed, and once it is gone to.
        keys.press("/needle", row=0, column=column)
        assert keys.shown()[0].endswith("aneedle>")
        keys.press("\n", row=0, column=column)
        keys.press("n", row=1, column=column)
        assert keys.shown()[1].endswith("aneedle>")
        keys.press("g", row=0, column=0)
        keys.press("n", row=0, column=column)
        # A match after characters two columns wide, one of which is then half left of the window.
        keys.press("g", row=0, column=0, top=0)
        keys.press("jjjjj", row=5, column=0, top=5)
        keys.press("/needle\n", row=5, column=129 - width, top=5)
        assert keys.shown()[0].endswith(wide + "xxneedle>")
        # One which is wider than the window is shown from its start.
        keys.press("/" + "y" * 100 + "\n", row=30, column=50)
        # A click where a match starts scrolls nothing, as no click does.
        keys.press("g", row=0, column=0)
        keys.press("/needle\n", row=0, column=column)
        keys.press("G", row=31, column=column, top=31 - 21)
        shown = 153 - column
        assert keys.shown()[21] == "c" * shown + "needle"[: width - shown - 1] + ">"
        keys.press(f"\x1b[<0;{shown + 1};22M", row=31, column=column)
        assert keys.pager.text.buffer.document.cursor_position_col == 153

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize(
    ("line", "end"),
    [("row {:03d} " + "x" * 192, "x" * 39 + ">"), ("\u754c" * 100, "\u754c" * 19 + " >")],
    ids=["narrow characters", "wide characters"],
)
def test_pager_jump_to_the_end_leaves_chopped_lines_scrolled_sideways_as_they_were(toolbar_app, line, end) -> None:
    """The cursor goes to the last line, and no further along it than the window shows of it."""
    app, pipe, _ = toolbar_app
    lines = [line.format(index) for index in range(100)]

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        top, half = len(lines) - info.window_height, info.window_width // 2
        for key in ("G", "\x1b[F"):
            keys.press(key, row=99, column=0, top=top)
            shown = keys.shown()[-1].removesuffix(">").rstrip()
            assert shown == lines[99][: len(shown)] != ""
            keys.press("g", row=0, column=0, top=0)
        keys.press("\x1b[C", top=0, column=half)
        keys.press("G", row=99, column=half, top=top)
        assert keys.shown()[-1].endswith(end)
        # The rows above are read from there.
        keys.press("k", top=top - 1, column=half)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize(
    ("before", "column"),
    [(0, 0), (73, 0), (74, 1), (150, 77)],
    ids=["at the start of the line", "at the last column shown", "partly under the mark", "right of the window"],
)
def test_pager_looks_for_the_match_before_the_end_of_the_text_in_all_of_its_last_line(toolbar_app, before, column) -> None:
    """A jump to the end of the text is to there, though chopped lines are not scrolled sideways to show it.

    The cursor was left at the last column shown of the last line, and a match which ended in that column, or
    began right of it, was not before the cursor.
    """
    app, pipe, _ = toolbar_app
    lines = ["-" * before + "needle" + "-" * (194 - before) for _ in range(100)]

    def script(keys) -> None:
        top = len(lines) - keys.pager.text.window.render_info.window_height
        keys.press("G", row=99, column=0, top=top)
        keys.press("?needle", row=99, column=column, top=top)
        keys.press("\n", row=99, column=column, top=top)
        assert keys.pager.text.buffer.document.cursor_position_col == before
        keys.press("n", row=98, column=column, top=top)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_jump_to_the_end_scrolls_chopped_lines_no_further_sideways_than_the_lines_there_reach(toolbar_app) -> None:
    """The end of the widest line shown is as far as there is anything to scroll to, as it is for a key which scrolls."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d} " + "x" * 192 for index in range(78)] + [f"row {index:03d}" for index in range(78, 100)]
    lines[90] = "y" * 30

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        top, half = len(lines) - info.window_height, info.window_width // 2
        assert half > 30
        keys.press("\x1b[C", top=0, column=half)
        keys.press("G", row=99, column=30, top=top)
        assert keys.shown() == [""] * info.window_height
        keys.press("\x1b[D", top=top, column=0)
        assert keys.shown()[-1] == "row 099"

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_scrolling_past_the_end_keeps_chopped_lines_where_they_are_scrolled_to(toolbar_app) -> None:
    """The window shows no less than a screen of the text, so a line can stay in it which was asked to be scrolled past.

    Where no line reached the column from the line which was asked for down, the text was shown from the end of
    the widest of those, though a line which did reach the column was still on the screen.
    """
    app, pipe, _ = toolbar_app
    lines = ["short"] * 23
    lines[1] = "x" * 120

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        top, half = len(lines) - info.window_height, info.window_width // 2
        assert top == 1
        keys.press("j", top=top, column=0)
        keys.press("l", top=top, column=half)
        for key in ("j", " ", "d"):
            keys.press(key, top=top, column=half)
            assert keys.shown()[0] == "x" * (120 - half)
        # A jump to the end and a key which scrolls sideways, before a frame has shown where the jump went.
        keys.press("g", top=0, column=0)
        keys.press("G\x1b[C", top=top, column=half)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_goes_to_the_only_match_from_the_edge_of_the_window_it_is_just_past(toolbar_app, chop) -> None:
    """A search which reaches the end of the text goes on from its start, and can find a match where it started from.

    The cursor is then where it was put to look from, which was taken for nothing having been found.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]
    lines[150] = "needle"

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        keys.press("/needle\n", row=150, top=150 - height + 1)
        # The match is on the first row under the window, and a search back starts where it begins.
        keys.press("k", top=150 - height)
        keys.press("N", row=150, top=150 - height + 1)
        # Forwards, with the match on the row above the window, the search goes around to it.
        keys.press("j", top=150 - height + 2)
        for rows in range(3, height + 2):
            keys.press("j", top=150 - height + rows)
        keys.press("n", row=150, top=150)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


def test_pager_next_match_is_looked_for_from_the_start_of_the_text(toolbar_app) -> None:
    """Scrolled sideways, the text is searched from the side the last match left by, which can be where it begins.

    One place before that, to find a match which begins there, is the last place in the text as Python counts.
    """
    app, pipe, _ = toolbar_app
    lines = ["", "needle".ljust(40, "x") + "needle" + "x" * 200, *(f"row {index:03d}" for index in range(100)), "needle"]

    def script(keys) -> None:
        keys.press("/needle\n", row=1, top=0)
        keys.press("g", row=0, top=0)
        keys.press("l", top=0, column=40)
        keys.press("n", row=1, top=0)
        # One which begins at the side is the next one, and not passed.
        keys.press("l", top=0, column=40)
        keys.press("n", row=1, top=0, column=40)
        assert keys.pager.text.buffer.document.cursor_position_col == 40

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize("how", ["pasted", *SelectionType])
def test_pager_keeps_what_is_typed_on_both_sides_of_lines_put_in_a_search(toolbar_app, how) -> None:
    """Only the first of the lines is kept, and all of what was typed. What came after the cursor went with the rest."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    lines[50] = "fooabar"
    if how == "pasted":
        put = "\x1b[200~a\nb\x1b[201~"
    else:
        # Lines which were copied as such go on lines of their own in a prompt, and a block next to the cursor.
        app.main_session.app.clipboard.set_data(ClipboardData("a\nb", how))
        put = "\x19"

    def script(keys) -> None:
        field = keys.pager.search.control.buffer
        # The left arrow three times, which puts the cursor before the last three characters.
        keys.press("/foobar" + "\x1b[D" * 3, row=0)
        keys.press(put, row=0)
        assert (field.text, field.cursor_position) == ("fooabar", 4)
        keys.press("\n", row=50)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_looks_for_the_first_line_of_what_is_pasted_to_search_for(toolbar_app) -> None:
    """A terminal gives what is pasted as it is, lines and all, and a match is in one line.

    Looked for as a whole, the lines were found where the text has them one after the other. They are marked
    line by line, though, so no match was marked there, and the next match was looked for among none.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    lines[10], lines[11], lines[40] = "ab", "cd", "ab"

    def script(keys) -> None:
        searched = keys.pager._control.search_state
        keys.press("/\x1b[200~ab\ncd\x1b[201~", row=0, top=0)
        assert keys.pager.search.control.buffer.text == "ab"
        keys.press("\n", row=10, top=0)
        assert searched.text == "ab"
        keys.press("n", row=40)
        keys.press("N", row=10)
        # What is typed after the paste is looked for with its first line.
        keys.press("g", row=0, top=0)
        keys.press("/r\x1b[200~ow 03\r\nrow\x1b[201~3\n", row=33)
        assert searched.text == "row 033"

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_marks_the_match_which_was_last_gone_to_apart_from_the_others(toolbar_app, chop) -> None:
    """The cursor is hidden, so nothing else says which of the matches on the screen is the one which was gone to."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    current = f"class:{Cmd2Style.PAGER_SEARCH_CURRENT}"

    def script(keys) -> None:
        window = keys.pager.text.window

        def marked(number: int) -> list[bool | None]:
            """Say for each character of a line whether it is of the match gone to, or of another, or of none."""
            styles = [style for style, *_ in explode_text_fragments(window.render_info.ui_content.get_line(number))]
            return [current in style if "class:search" in style else None for style in styles[: len(lines[number])]]

        def of_row(gone_to: bool) -> list[bool | None]:
            return [gone_to] * 3 + [None] * 4

        keys.press("/row\n", row=0, top=0)
        assert [marked(number) for number in range(3)] == [of_row(True), of_row(False), of_row(False)]
        keys.press("n", row=1, top=0)
        assert [marked(number) for number in range(3)] == [of_row(False), of_row(True), of_row(False)]
        keys.press("N", row=0, top=0)
        keys.press("n", row=1, top=0)
        # Scrolling moves the cursor, and not the match which the next one is counted from.
        keys.press("j", row=1, top=1)
        keys.press("k", row=0, top=0)
        assert [marked(number) for number in range(3)] == [of_row(False), of_row(True), of_row(False)]
        # A search which finds nothing has gone to no match.
        keys.press("/zzz\n", row=0, top=0)
        assert [marked(number) for number in range(3)] == [[None] * 7] * 3

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)
    # The two are drawn differently by an application with cmd2's theme, and not by their colors alone.
    style = merge_styles([default_ui_style(), get_pt_theme()])
    gone_to, other = style.get_attrs_for_style_str(f"class:search {current}"), style.get_attrs_for_style_str("class:search")
    assert gone_to.bgcolor != other.bgcolor
    assert gone_to.underline != other.underline


@pytest.mark.parametrize("chop", [False, True])
def test_pager_search_which_is_typed_goes_to_a_match_which_is_marked(toolbar_app, chop) -> None:
    """A text can be found again inside a match, where it is not marked, and prompt-toolkit's own search goes there."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    lines[50] = "aaa"
    lines[99] = "aaa"

    def script(keys) -> None:
        def at() -> tuple[int, int]:
            document = keys.pager.text.buffer.document
            return document.cursor_position_row, document.cursor_position_col

        keys.press("G", row=99)
        keys.press("?aa\n", row=99)
        assert at() == (99, 0)
        keys.press("?\n", row=50)
        assert at() == (50, 0)
        # Forwards, the match which the cursor is at is the one found, and the search goes around from the end.
        keys.press("/aa\n", row=50)
        assert at() == (50, 0)
        keys.press("j")
        keys.press("/aa\n", row=99)
        assert at() == (99, 0)
        keys.press("G", row=99)
        keys.press("/aa\n", row=50)
        assert at() == (50, 0)
        # Nothing has been typed, and nothing was looked for before.
        keys.pager._control.search_state.text = ""
        keys.press("/\n", row=50)
        assert at() == (50, 0)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("key", ["n", "N"])
def test_pager_goes_nowhere_for_the_next_match_of_what_is_not_in_the_text(toolbar_app, key) -> None:
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]

    def script(keys) -> None:
        keys.press(" ", row=21, top=21)
        keys.press("/nothing\n", row=21, top=21)
        keys.press(key, row=21, top=21)
        keys.press("j", row=22, top=22)
        keys.press(key, row=22, top=22)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_goes_from_match_to_match_by_the_ones_which_are_marked(toolbar_app, chop) -> None:
    """A text can be found again one character on from where it was found, inside the match which is marked.

    The next match was looked for that way and the one before was not, so the way back was not the way there.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    lines[0], lines[3], lines[5] = "aaab", "aaaaa", "xaa"
    found = [(0, 0), (3, 0), (3, 2), (5, 1)]

    def script(keys) -> None:
        def at() -> tuple[int, int]:
            document = keys.pager.text.buffer.document
            return document.cursor_position_row, document.cursor_position_col

        keys.press("/aa\n", row=0, top=0)
        assert at() == found[0]
        # There and around to the first one again, and all the way back.
        for row, column in [*found[1:], found[0]]:
            keys.press("n", row=row, top=0)
            assert at() == (row, column)
        for row, column in reversed(found):
            keys.press("N", row=row, top=0)
            assert at() == (row, column)
        # Nothing else is found from the only match there is.
        keys.press("/xaa\n", row=5, top=0)
        for key in "nN":
            keys.press(key, row=5, top=0)
            assert at() == (5, 0)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


def test_pager_search_from_a_row_of_a_tall_line_finds_what_begins_that_row(toolbar_app) -> None:
    """A key which scrolls puts the cursor where the first row shown begins, which is where a search then starts."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns

    def row(text: str = "") -> str:
        return text + "-" * (columns - len(text))

    tall = [row() for _ in range(30)]
    tall[1] = tall[10] = row("needle")
    lines = ["".join(tall)[:-1]] + ["below"] * 30

    def script(keys) -> None:
        document = lambda: keys.pager.text.buffer.document  # noqa: E731
        keys.press("j", row=0, top=(0, 1))
        assert document().cursor_position_col == columns
        keys.press("/needle\n", row=0, top=(0, 1))
        assert document().cursor_position_col == columns
        keys.press("n", row=0, top=(0, 1))
        assert document().cursor_position_col == 10 * columns
        # The same on the last row which the window starts on, and back up from there.
        keys.press("G", row=30)
        keys.press("g", row=0, top=(0, 0))
        for rows in range(1, 9):
            keys.press("j", top=(0, rows))
        assert document().cursor_position_col == 8 * columns
        keys.press("j", top=(1, 0))
        keys.press("k", top=(0, 8))
        assert document().cursor_position_col == 8 * columns

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_looks_for_the_match_before_from_the_side_of_the_window_which_the_last_one_left_by(toolbar_app) -> None:
    """A search back finds what ends where it starts from, so it starts from the edge, and not from one place before it."""
    app, pipe, _ = toolbar_app
    lines = ["-" * 200 for _ in range(30)]
    lines[0] = "x" + "-" * 38 + "x" + "-" * 160
    lines[2] = "-" * 75 + "abcd" + "-" * 41 + "abcd" + "-" * 76

    def script(keys) -> None:
        document = lambda: keys.pager.text.buffer.document  # noqa: E731
        half = keys.pager.text.window.render_info.window_width // 2
        keys.press("/x\n", row=0, column=0, top=0)
        assert document().cursor_position_col == 0
        # The match is left of the window, and so is the one which ends in the last column before the window.
        keys.press("l", top=0, column=half)
        keys.press("N", row=0, column=half - 1, top=0)
        assert document().cursor_position_col == half - 1
        # A match which ends in the last column shown, beside the mark, counted from one which is right of the window.
        keys.press("g", row=0, column=0, top=0)
        keys.press("/abcd\n", row=2, column=0, top=0)
        assert document().cursor_position_col == 2 * half - 5
        keys.press("n", row=2, column=half + 5, top=0)
        assert document().cursor_position_col == 3 * half
        keys.press("h", top=0, column=5)
        keys.press("h", top=0, column=0)
        keys.press("N", row=2, column=0, top=0)
        assert document().cursor_position_col == 2 * half - 5

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_looks_for_the_match_before_from_the_row_of_a_tall_line_which_the_window_starts_or_ends_on(toolbar_app) -> None:
    """The window shows a line taller than it is from any row of it, and a match can end where that row starts."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns

    def row(text: str = "") -> str:
        return "-" * (columns - len(text)) + text

    tall = [row() for _ in range(30)]
    tall[5] = tall[21] = tall[25] = row("needle")
    lines = ["".join(tall)[:-1]] + ["below"] * 30

    def script(keys) -> None:
        document = lambda: keys.pager.text.buffer.document  # noqa: E731
        height = keys.pager.text.window.render_info.window_height
        assert height == 22

        def column(number: int) -> int:
            return (number + 1) * columns - len("needle")

        keys.press("/needle\n", row=0, top=(0, 0))
        assert document().cursor_position_col == column(5)
        # Scrolled above the window, the match is the first one before what is shown.
        for rows in range(1, 7):
            keys.press("j", top=(0, rows))
        keys.press("N", row=0, top=(0, 5))
        assert document().cursor_position_col == column(5)
        # The last one is under the window, and another ends on the last row shown.
        keys.press("n", row=0, top=(0, 5))
        assert document().cursor_position_col == column(21)
        keys.press("n", row=0, top=(0, 5))
        assert document().cursor_position_col == column(25)
        for rows in range(4, -1, -1):
            keys.press("k", top=(0, rows))
        keys.press("N", row=0, top=(0, 0))
        assert document().cursor_position_col == column(21)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_measures_a_control_character_of_a_chopped_line_as_it_is_drawn(toolbar_app) -> None:
    """A window draws a control character as two characters or more, which a terminal gives no column to.

    Measured as a terminal draws them, lines of them were taken to end where they do not, and what
    followed them on a line could not be scrolled to.
    """
    app, pipe, _ = toolbar_app
    lines = ["\x00" * 50 + "TARGET" for _ in range(50)]

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        width, half = info.window_width, info.window_width // 2
        assert keys.shown()[0] == "^@" * (half - 1) + " >"
        keys.press("l", top=0, column=half)
        assert keys.shown()[0] == "^@" * (50 - half // 2) + "TARGET"[: width - (100 - half)]
        keys.press("l", top=0, column=2 * half)
        keys.press("l", top=0, column=106)
        keys.press("g", row=0, top=0, column=0)
        keys.press("/TARGET\n", row=0, top=0, column=106 - width)
        assert keys.shown()[0] == "^@" * (width // 2 - 3) + "TARGET"
        keys.press("g", row=0, top=0, column=0)
        # An odd column is the second one of a control character, which is then not drawn.
        keys.press("/A\n", row=0, top=0, column=103 - width)
        assert keys.shown()[0] == " " + "^@" * ((width - 4) // 2) + "TA>"

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@contextmanager
def drawing(pager):
    """Let a pager's frames be made without an application which is running to show them."""

    async def start() -> None:
        # Drawing a buffer starts to load its history, which takes an event loop.
        pager.text.buffer.load_history_if_not_yet_loaded()

    layout = Layout(pager.container, focused_element=pager.text)
    with set_app(Application(layout=layout, input=DummyInput(), output=DummyOutput())):
        asyncio.run(start())
        yield


@pytest.mark.parametrize("chop", [False, True])
@pytest.mark.parametrize("line", ["abcdefghij" * 500, "\x1b[31mabcde\x1b[0mfghij" * 50 + "x" * 4500], ids=["plain", "styled"])
def test_pager_takes_little_memory_to_show_a_screen_of_long_lines(chop, line) -> None:
    """A window has room for a few of a long line's characters, which is no reason to make a fragment of every one.

    A screen of chopped lines of 5,000 characters took 7 megabytes to open and 14 to look for something in.
    """
    text = "\n".join([line] * 22)

    def open_and_search(pager: Pager) -> tuple[int, int]:
        """Return the most memory in use at once as the first screen is drawn, and as it is drawn again for a search."""

        def draw() -> int:
            tracemalloc.reset_peak()
            content = pager._control.create_content(80, 22)
            for number in range(22):
                content.get_line(number)
            return tracemalloc.get_traced_memory()[1]

        with drawing(pager):
            tracemalloc.start()
            try:
                opened = draw()
                pager._control.search_state.text = "absent"
                return opened, draw()
            finally:
                tracemalloc.stop()

    # All that the process allocates meanwhile is counted, such as a table of a coverage tool which grows as code runs for
    # the first time, or what another thread does. That can be hundreds of kilobytes, but only now and then, while what
    # the pager takes is much the same every time. So peaks which are too high are measured again, with another pager.
    limit = 800_000
    peaks = []
    for _ in range(3):
        peaks.append(open_and_search(Pager(text, chop=chop)))
        if max(peaks[-1]) < limit:
            break
    assert max(peaks[-1]) < limit, peaks


@contextmanager
def allocating_less_than(size: int):
    """Check how much memory was in use at once, besides what was before."""
    tracemalloc.start()
    try:
        yield
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < size, peak


@pytest.mark.parametrize("above", [0, 3000], ids=["its start", "its middle"])
def test_pager_marks_only_the_rows_it_shows_of_a_long_wrapped_line(above) -> None:
    """Every match of a line was marked for every frame, though nearly all were on rows above or under the window."""
    pager = Pager("x" * 500_000 + "\nxx", chop=False)
    control = pager._control
    control.search_state.text = "x"
    with drawing(pager):
        # The second line is measured and found to have matches as any other, and is under the window.
        control.create_content(80, 22).get_line(1)
        control.first_row = above
        pager.text.buffer.cursor_position = 80 * above
        with allocating_less_than(2_000_000):
            fragments = control.create_content(80, 22).get_line(0)
    # A window goes through every character it is given, on each row above it as well.
    assert [text for _, text in fragments] == ["x"] * 80 * 22
    assert all("class:search" in style for style, _ in fragments)


@pytest.mark.parametrize(
    ("position", "backward", "found"),
    [(250_000, False, 250_001), (250_000, True, 249_999), (500_001, True, 499_999), (500_002, False, 0), (0, True, 500_002)],
    ids=["after", "before", "in the line before", "around to the first", "around to the last"],
)
def test_pager_keeps_no_match_but_the_one_it_looks_for(position, backward, found) -> None:
    """A list of all the matches in a line of 500,000 of them took 70 megabytes to pick one from."""
    pager = Pager("x" * 500_000 + "\nyx", chop=True)
    with drawing(pager), allocating_less_than(4_000_000):
        assert pager._control.find("x", position, backward=backward) == found


def test_pager_keeps_no_more_of_the_lines_it_has_shown_than_there_is_room_for(monkeypatch) -> None:
    """The lines a reader has been past are kept for the next frame, and were counted whatever their length."""
    # Little room is as good as much to tell, and is filled much sooner.
    monkeypatch.setattr(pager_module, "_PARSED_SIZE", 1 << 16)
    line = "\x1b[31ma\x1b[0mb" * 50
    text = "\n".join([line] * 30)

    def show_every_line(pager: Pager) -> None:
        get_line = line_getter(pager)
        for number in range(30):
            get_line(number)

    # Only what the pager keeps is counted. Code which runs for the first time keeps memory of its own, and so does a
    # coverage tool as it first sees each function, by hundreds of kilobytes at once when one of its tables grows. So the
    # same lines are shown on another pager first.
    show_every_line(Pager(text, chop=False))
    pager = Pager(text, chop=False)
    get_line = line_getter(pager)
    tracemalloc.start()
    try:
        show_every_line(pager)
        kept = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert kept < 100_000, kept
    # The last one shown is still there for the next frame.
    assert get_line(29) is get_line(29)


def test_pager_keeps_the_rows_of_wrapped_lines_for_no_width_but_the_last() -> None:
    """A window which is resized by dragging it has many widths, and the rows for each were kept until the pager closed."""

    def drag(pager: Pager) -> Sequence[int]:
        for width in range(80, 19, -10):
            rows = pager._control.row_starts(0, width)
        return rows

    # As in the test above, only what the pager keeps is counted, so the same is done on another pager first.
    drag(Pager("\u754c" * 5000, chop=False))
    pager = Pager("\u754c" * 5000, chop=False)
    control = pager._control
    tracemalloc.start()
    try:
        rows = drag(pager)
        kept = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    # The space which ends the line is on a row of its own.
    assert len(rows) == 501
    # A list of them for every width took 62 kilobytes, and one for the last width alone takes 19.
    assert kept < 10_000, kept
    # They are still there for the next frame.
    assert control.row_starts(0, 20) is rows


def test_pager_styles_the_part_of_a_chopped_line_it_shows_as_it_would_the_whole_line() -> None:
    """Only the part in the window is parsed and marked, and the styles and matches before it can reach into it."""
    sequences = ["\x1b[31m", "\x1b[1m", "\x1b[4;32m", "\x1b[22m", "\x1b[0m", "\x1b[m"]
    randomizer = random.Random(6)
    # Most lines are longer than the window and some are shorter.
    pieces = [*sequences, *"aaaaaaaabbb", "\n"]
    for searched in ["a", "aa", "aba", "absent"]:
        text = "".join(randomizer.choices(pieces, k=250))
        pager = Pager(text, chop=True)
        pager._control.search_state.text = searched
        expected = []
        for line in parsed_whole(text)[1]:
            marked = [(style, char, False) for style, char in line]
            for match in re.finditer(searched, "".join(char for _, char in line)):
                for column in range(*match.span()):
                    marked[column] = (*marked[column][:2], True)
            # The space which ends a line, as a place for the cursor after it.
            expected.append([*marked, ("", " ", False)])
        # The cursor is at the end of the text, which the pager does not scroll sideways to show.
        pager.text.buffer.cursor_position = len(pager.text.text)
        with drawing(pager):
            for first in range(0, 40, 7):
                pager._control.first_column = first
                content = pager._control.create_content(10, 22)
                for number, line in enumerate(expected):
                    shown = [
                        (style.replace(" class:search ", ""), char, "class:search" in style)
                        for style, char in by_character(content.get_line(number))
                    ]
                    wanted = line[first : first + 10] or [("", " ", False)]
                    # All of the line but the space which ends it.
                    if len(line) - 1 > first + 10:
                        wanted[-1] = (f"class:{Cmd2Style.PAGER_LINE_CONTINUES}", ">", False)
                    assert shown == wanted, (text, searched, first, number)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_marks_what_is_selected_with_the_mouse(chop) -> None:
    """An application can let prompt-toolkit have the mouse, and what it selects is then shown as selected."""
    pager = Pager("first\n\nthird", chop=chop)
    buffer = pager.text.buffer
    buffer.cursor_position = 2
    buffer.start_selection()
    buffer.cursor_position = len("first\n\nth")
    with drawing(pager):
        content = pager._control.create_content(80, 22)
        lines = [by_character(content.get_line(number)) for number in range(3)]
    selected = ["".join(char for style, char in line if "class:selected" in style) for line in lines]
    assert [text.rstrip() for text in selected] == ["rst", "", "th"]
    # A line with nothing in it has a space to show that it is selected.
    assert selected[1] == " "


def test_pager_frame_of_chopped_lines_is_freed_when_the_next_one_is_drawn() -> None:
    """What a window shows of chopped lines is made anew for every frame, and holds the lines it was made from.

    One which refers to itself is kept until the garbage collector next looks for such, which is many frames
    of a text with a long line in it, each with that line's characters and their styles.
    """
    pager = Pager("x" * 200 + "\ny", chop=True)
    whole = UIContent(get_line=lambda _number: [("", "x" * 200)], line_count=2, cursor_position=Point(x=0, y=0))
    collecting = gc.isenabled()
    gc.disable()
    try:
        frame = _ChoppedContent(whole, pager._control, 80)
        assert frame.get_line(0) == [("", "x" * 79), (f"class:{Cmd2Style.PAGER_LINE_CONTINUES}", ">")]
        freed = weakref.ref(frame)
        del frame
        assert freed() is None
    finally:
        if collecting:
            gc.enable()


def test_pager_measures_a_long_line_once_to_scroll_sideways(toolbar_app, monkeypatch) -> None:
    """Where a column is in a line of wide characters takes adding up all before it, which is not to be done for each key.

    It took a second for each with a screen of lines of 500,000 of them, scrolled to near their end.
    """
    app, pipe, _ = toolbar_app
    length = 40_000
    lines = ["界" * length + "needle" + "界" * 200] * 30
    measured = []
    width = pager_module._width

    def counting(text: str) -> int:
        measured.append(len(text))
        return width(text)

    monkeypatch.setattr(pager_module, "_width", counting)

    def script(keys) -> None:
        far = 2 * length + len("needle") + 1 - 80
        keys.press("/needle\n", row=0, column=far)
        keys.press("h", column=far - 40)
        frames = len(keys.states)
        measured.clear()
        for presses in range(2, 6):
            keys.press("h", column=far - 40 * presses)
        # A screen of text for each frame, and what it takes to find where that begins in each line. The toolbar
        # is drawn again every so often, so the slower a key is handled the more frames there are.
        frames = len(keys.states) - frames
        assert sum(measured) < (frames + 1) * 22 * 3 * pager_module._WIDTH_STRIDE

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize("searched", ["a", "aa"])
def test_pager_looks_through_a_long_line_once_for_its_matches(toolbar_app, monkeypatch, searched) -> None:
    """A match begins after the end of the one before, so each is found from the ones before it, back to the first.

    It took half a second for each key which scrolls sideways, near the end of a screen of lines of 500,000
    matches, and as long to go from one of them to the next.
    """
    app, pipe, _ = toolbar_app
    length = 20_000
    found = []
    pattern = pager_module._PagerControl._pattern

    class Counting:
        def __init__(self, compiled) -> None:
            self._pattern = compiled

        def search(self, *args) -> re.Match[str] | None:
            return self._pattern.search(*args)

        def finditer(self, *args) -> Iterator[re.Match[str]]:
            for match in self._pattern.finditer(*args):
                found.append(match)
                yield match

    def counting(*args, **kwargs) -> Counting:
        return Counting(pattern(*args, **kwargs))

    monkeypatch.setattr(pager_module._PagerControl, "_pattern", counting)

    def script(keys) -> None:
        # The last of them is found from the end, and shown at the side of the window.
        keys.press("G", column=0)
        far = length - 80
        keys.press(f"?{searched}\n", column=far)
        keys.press("h", column=far - 40)
        frames = len(keys.states)
        found.clear()
        for presses in range(2, 6):
            keys.press("h", column=far - 40 * presses)
        for key in "nNnN":
            position = keys.pager.text.buffer.cursor_position
            keys.press(key, column=None)
            assert keys.pager.text.buffer.cursor_position != position
        # A screen of matches for each frame, and the ones from the nearest place before it in each line. As above,
        # there can be any number of frames.
        frames = len(keys.states) - frames
        assert len(found) < (frames + 1) * 22 * 2 * 256

    drive_pager(app, pipe, "\n".join(["a" * length] * 30), chop=True, script=script)


def test_pager_finds_matches_in_a_line_as_if_it_looked_for_all_before_them(monkeypatch) -> None:
    monkeypatch.setattr(pager_module, "_MATCH_STRIDE", 4)
    randomizer = random.Random(9)
    lines = ["".join(randomizer.choices("aAb", k=randomizer.randrange(40))) for _ in range(300)]
    pager = Pager("\n".join(lines), chop=True)
    for number, line in enumerate(lines):
        searched = "".join(randomizer.choices("aAb", k=randomizer.randrange(1, 5)))
        pager._control.search_state.ignore_case = to_filter(randomizer.random() < 0.5)
        flags = re.IGNORECASE if pager._control.search_state.ignore_case() else re.NOFLAG
        spans = [match.span() for match in re.finditer(searched, line, flags)]
        matches = pager._control.matches(searched, number)
        # In no order, as a reader who scrolls both ways asks for them.
        for _ in range(5):
            start, stop = sorted(randomizer.choices(range(len(line) + 1), k=2))
            shown = [first for first, end in spans if end > start and first < stop]
            assert list(matches.between(start, stop)) == shown, (line, searched, start, stop)
            before = [first for first, end in spans if end <= stop]
            assert matches.last_before(stop) == (before[-1] if before else None), (line, searched, stop)


def test_width_of_characters_which_are_counted_together_is_the_one_a_window_draws_them_on() -> None:
    """Characters of one width are counted by what they are. Which ones those are has to agree with prompt-toolkit."""
    every = "".join(map(chr, range(0x110000)))
    narrow = "".join(re.findall(f"[{pager_module._NARROW}]+", every))
    wide = "".join(re.findall(f"[{pager_module._WIDE}]+", every))
    assert len(narrow + wide) > 30_000
    assert [char for char in narrow if get_cwidth(char) != 1] == []
    assert [char for char in wide if get_cwidth(char) != 2] == []
    # One which is drawn as something else, as a space which does not break a line is, is drawn as wide.
    drawn = Char.display_mappings
    assert [char for char in {*narrow, *wide} & {*drawn} if get_cwidth(drawn[char]) != get_cwidth(char)] == []
    # They are counted as that, each kind alone and both together.
    assert pager_module._width(narrow) == len(narrow)
    assert pager_module._width(wide) == 2 * len(wide)
    assert pager_module._width(wide + narrow) == 2 * len(wide) + len(narrow)


def test_width_of_a_text_is_found_without_measuring_each_of_its_characters(monkeypatch) -> None:
    """Each was measured by itself, which took most of a second for the first jump to the end of a screen of long lines."""
    measured = []

    def counting(text: str) -> int:
        measured.append(len(text))
        return get_cwidth(text)

    monkeypatch.setattr(pager_module, "get_cwidth", counting)
    monkeypatch.setattr(pager_module, "_CHAR_WIDTHS", type(pager_module._CHAR_WIDTHS)())
    assert pager_module._width("plain \u754c\u9762 d\u00e9j\u00e0 \ud55c\uae00 \u2500\u2502" * 100) == 100 * 23
    assert measured == []
    # One of the others is measured the first time there is one.
    assert pager_module._width("\u754ce\u0301\x00\U0001f600" * 100) == 100 * (2 + 1 + 2 + 2)
    assert sum(measured) < 10


@pytest.mark.parametrize(
    ("line", "searched", "runs"),
    [("a" * 20_000, "aa", 1), (("-" * 60 + " x ") * 300, "---", 300)],
    ids=["all of a line", "rulers"],
)
def test_pager_passes_matches_which_touch_at_once(monkeypatch, line, searched, runs) -> None:
    """A match of a text which can begin inside another is only found from the ones before it, and there can be many."""
    found = []
    pattern = pager_module._PagerControl._pattern

    class Counting:
        def __init__(self, compiled) -> None:
            self._pattern = compiled

        def search(self, *args) -> re.Match[str] | None:
            return self._pattern.search(*args)

        def finditer(self, *args) -> Iterator[re.Match[str]]:
            for match in self._pattern.finditer(*args):
                found.append(match)
                yield match

    def counting(*args, **kwargs) -> Counting:
        return Counting(pattern(*args, **kwargs))

    monkeypatch.setattr(pager_module._PagerControl, "_pattern", counting)
    matches = Pager(line, chop=True)._control.matches(searched, 0)
    expected = [match.start() for match in re.finditer(searched, line) if match.end() > len(line) - 50]
    assert list(matches.between(len(line) - 50, len(line))) == expected
    # One for each place and one for each run, besides the ones from the last of the places.
    assert len(found) < len(line) / 256 + runs + 2 * 256


def test_pager_finds_columns_in_a_line_as_if_it_added_up_all_before_them(monkeypatch) -> None:
    monkeypatch.setattr(pager_module, "_WIDTH_STRIDE", 4)
    randomizer = random.Random(8)
    for _ in range(300):
        line = "".join(randomizer.choices(["a", "b", "界", "\u0301", "\x00", "\x9c"], k=randomizer.randrange(30)))
        widths = [sum(pager_module._char_width(char) for char in line[:column]) for column in range(len(line) + 1)]
        columns = pager_module._Columns(line)
        for column in randomizer.choices(range(len(line) + 1), k=5):
            assert columns.before(column) == widths[column], (line, column)
        for width in randomizer.choices(range(widths[-1] + 3), k=5):
            first = next((column for column, before in enumerate(widths) if before >= width), len(line))
            assert columns.at(width) == first, (line, width)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_draws_the_marks_on_a_character_in_the_last_column(toolbar_app, chop) -> None:
    """A window drops what takes no column once the row is full, which an accent on its last character is after."""
    app, pipe, _ = toolbar_app
    app.main_session.output.size = Size(rows=10, columns=10)
    accented = "e\u0301"
    # A chopped line which goes on has the mark which says so in the last column, and not a character.
    after, repeated = ("", 10) if chop else ("abc", 13)
    lines = [
        f"123456789{accented}{after}",
        # Two marks on a wide character, and one on a character which a window draws as two others.
        f"12345678界\u0301\u0323{after}",
        f"12345678\x03\u0301{after}",
        # At the end of a line, and for every character.
        f"123456789{accented}",
        accented * repeated,
        *["row"] * 20,
    ]

    def script(keys) -> None:
        rows = keys.shown()
        whole = [f"123456789{accented}", "12345678界\u0301\u0323", "12345678^C", f"123456789{accented}", accented * 10]
        if chop:
            assert rows[:5] == whole
        else:
            assert rows[:8] == [whole[0], "abc", whole[1], "abc", whole[2], "abc", whole[3], ""]
        # A click on a row under that one, or on the column itself, is on the character shown there.
        column, row = (9, 5) if chop else (2, 2)
        keys.press(f"\x1b[<0;{column + 1};{row}M", row=4 if chop else 0)
        assert keys.pager.text.buffer.document.cursor_position_col == (2 * 9 if chop else 9 + len(accented) + 2)
        # It is marked with its character when that is searched for.
        keys.press("g", row=0)
        keys.press(f"/{accented}\n", row=0)
        assert keys.shown()[0] == whole[0]
        cell = app.main_session.app.renderer._last_screen.data_buffer[0][9]
        assert "class:search" in cell.style

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


def test_pager_marks_a_chopped_line_which_goes_on_right_of_the_window(toolbar_app) -> None:
    """The last column says so, as less does, or a reader cannot tell that there is more of the line to scroll to."""
    app, pipe, _ = toolbar_app
    app.main_session.output.size = Size(rows=20, columns=10)
    wide = "\u754c"
    accented = "e\u0301"
    # Each line, and what is shown of it at first and after scrolling to the right by half a window.
    expected = [
        ("123456789", "123456789", "6789"),
        ("1234567890", "1234567890", "67890"),
        ("12345678901", "123456789>", "678901"),
        # What goes on can be spaces, which a reader cannot tell without scrolling there.
        ("1234567890  ", "123456789>", "67890"),
        ("12345678" + wide, "12345678" + wide, "678" + wide),
        # No character is cut in half by the mark, nor by the side of the window.
        ("12345678" + wide + "x", "12345678 >", "678" + wide + "x"),
        ("123456789" + wide, "123456789>", "6789" + wide),
        (wide * 20, wide * 4 + " >", " " + wide * 4 + ">"),
        ("123456789" + accented, "123456789" + accented, "6789" + accented),
        ("12345678" + accented + "x", "12345678" + accented + "x", "678" + accented + "x"),
        ("12345678" + accented + "xy", "12345678" + accented + ">", "678" + accented + "xy"),
        # A window draws this character as four others.
        ("1234567\x80abc", "1234567  >", "67<80>abc"),
        ("", "", ""),
    ]
    lines = [line for line, _, _ in expected]

    def marks() -> list[int]:
        """Return the rows whose last column is drawn in the style of the mark."""
        rows = app.main_session.app.renderer._last_screen.data_buffer
        return [row for row in range(len(lines)) if f"class:{Cmd2Style.PAGER_LINE_CONTINUES}" in rows[row][9].style]

    def script(keys) -> None:
        assert keys.shown()[: len(lines)] == [shown for _, shown, _ in expected]
        assert marks() == [row for row, (_, shown, _) in enumerate(expected) if shown.endswith(">")]
        keys.press("\x1b[C", top=0, column=5)
        assert keys.shown()[: len(lines)] == [shown for _, _, shown in expected]
        assert marks() == [7]

    drive_pager(app, pipe, "\n".join([*lines, *["row"] * 30]), chop=True, script=script)


@pytest.mark.parametrize(("width", "rows"), [(1, ["a", " "]), (2, ["a>", " >"]), (3, ["ab>", "\u754c>"])])
def test_pager_marks_chopped_lines_only_in_a_window_with_room_for_some_of_them(width, rows) -> None:
    pager = Pager("abcdef\n" + "\u754c" * 5, chop=True)
    with drawing(pager):
        content = pager._control.create_content(width, 5)
        assert [fragment_list_to_text(content.get_line(number)) for number in range(2)] == rows


def test_pager_click_on_the_mark_of_a_chopped_line_moves_nothing(toolbar_app) -> None:
    """The character under the mark is not shown, so a click there is on no character."""
    app, pipe, _ = toolbar_app
    wide = "\u754c"
    lines = ["x" * 200, wide * 100, *["row"] * 50]

    def script(keys) -> None:
        document = lambda: keys.pager.text.buffer.document  # noqa: E731
        keys.press("\x1b[<0;79;1M", row=0, column=0)
        assert document().cursor_position_col == 78
        # The mark of each line, and the column which is left empty before that of the second.
        for column, row in ((79, 0), (79, 1), (78, 1)):
            keys.press(f"\x1b[<0;{column + 1};{row + 1}M", row=0, column=0)
            assert document().cursor_position_col == 78
        keys.press("\x1b[<0;78;2M", row=1, column=0)
        assert document().cursor_position_col == 38

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_next_match_can_be_one_which_the_mark_of_a_chopped_line_covers(toolbar_app) -> None:
    """A match which begins under the mark is not shown, so it is past the edge of what is."""
    app, pipe, _ = toolbar_app
    # Searched for, scrolled left until the first is past the right edge, and looked for again.
    lines = ["a" * 79 + "n" + "b" * 80 + "n" + "c" * 80, *["row"] * 50]

    def script(keys) -> None:
        buffer = keys.pager.text.buffer
        # One column further than without a mark, so that the match is left of it.
        keys.press("/n\n", row=0, column=1)
        assert keys.shown()[0] == "a" * 78 + "n>"
        keys.press("\x1b[D", row=0, column=0)
        assert keys.shown()[0] == "a" * 79 + ">"
        keys.press("n", row=0, column=1)
        assert buffer.cursor_position == 79
        keys.press("n", row=0, column=82)
        assert buffer.cursor_position == 160

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_click_on_a_row_which_shows_nothing_of_its_chopped_line_moves_nothing(toolbar_app) -> None:
    """A line which ends left of the window leaves its row empty, and a click there is on no character of it.

    prompt-toolkit takes a click on a row it drew nothing on for one on the first character of the text.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d} " + "x" * 192 for index in range(100)]
    lines[30] = "short"

    def script(keys) -> None:
        document = lambda: keys.pager.text.buffer.document  # noqa: E731
        info = keys.pager.text.window.render_info
        top, half = info.window_height - 1, info.window_width // 2
        keys.press(" ", top=top, column=0)
        keys.press("l", top=top, column=half)
        assert keys.shown()[30 - top] == ""
        before = (document().cursor_position_row, document().cursor_position_col)
        for column in (0, 5, half):
            # A press without the release. A terminal counts columns and rows from one.
            keys.press(f"\x1b[<0;{column + 1};{30 - top + 1}M", row=top, top=top, column=half)
            assert (document().cursor_position_row, document().cursor_position_col) == before
        # The rows around it are clicked on as before.
        keys.press(f"\x1b[<0;6;{30 - top + 2}M", row=31, top=top, column=half)
        assert document().cursor_position_col == half + 5

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_click_on_a_chopped_line_is_on_the_column_which_is_shown_there(toolbar_app) -> None:
    """A terminal which reports the mouse says which column of the window was clicked, which is not that column of the line."""
    app, pipe, _ = toolbar_app
    wide = "\u754c"
    lines = ["".join(f"{number:09d} " for number in range(300)), "a" + wide * 200]

    def click(keys, column: int, row: int) -> None:
        # A press without the release, two of which close together select a word. A terminal counts columns and rows from one.
        keys.press(f"\x1b[<0;{column + 1};{row + 1}M", None, None)

    def script(keys) -> None:
        document = lambda: keys.pager.text.buffer.document  # noqa: E731
        keys.press("\x1b[C", top=0, column=40)
        click(keys, 10, 0)
        assert (document().cursor_position_row, document().cursor_position_col) == (0, 50)
        # Half of a wide character is left of the window, and the column which is empty for it is before the next one.
        click(keys, 1, 1)
        assert (document().cursor_position_row, document().cursor_position_col) == (1, 21)
        click(keys, 0, 1)
        assert (document().cursor_position_row, document().cursor_position_col) == (1, 21)
        # A click scrolls nothing, and scrolling goes on from where the window is.
        keys.press("\x1b[C", top=0, column=80)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


def test_pager_horizontal_scrolling_stops_at_the_widest_line_shown(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]
    lines[5] = "a wider row"

    def script(keys) -> None:
        keys.press("\x1b[C", top=0, column=len(lines[5]))
        keys.press("\x1b[C", top=0, column=len(lines[5]))
        # The wider row leaves the window, and nothing left in it reaches that far.
        for top in range(1, 6):
            keys.press("j", top=top, column=len(lines[5]))
        keys.press("j", top=6, column=len("row 006"))
        keys.press("\x1b[D", top=6, column=0)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_scrolling_before_first_render(chop) -> None:
    pager = Pager("row\n" * 100, chop=chop)
    # Keys can arrive before the first frame is drawn, when the window still has no
    # rendered geometry to scroll against.
    assert pager.text.window.render_info is None
    event = SimpleNamespace(current_buffer=pager.text.buffer)
    pager._scroll_page(event, pages=1.0)
    pager._scroll(event, 1)
    pager._scroll_horizontal(event, 1)
    assert pager.text.buffer.cursor_position == 0
    assert pager._control.first_column == 0


@pytest.mark.parametrize("chop", [False, True])
def test_pager_half_page_scrolling(toolbar_app, chop) -> None:
    """Half-page keys move half of what the full-page keys move, and never zero rows."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(200)]

    def script(keys) -> None:
        page_rows = max(1, keys.pager.text.window.render_info.window_height - 1)
        half_rows = max(1, int(page_rows * 0.5))
        # A half page has to be a distinct, smaller step for this test to mean
        # anything. The pager's own arithmetic is what decides the row it lands on.
        assert 0 < half_rows < page_rows
        keys.press("d", row=half_rows)
        keys.press("d", row=2 * half_rows)
        keys.press("u", row=half_rows)
        keys.press("\x04", row=2 * half_rows)  # Ctrl-D.
        keys.press("\x15", row=half_rows)  # Ctrl-U.
        # Half-page steps stay half a page next to a full one taken from the same row.
        keys.press("g", row=0)
        keys.press("\x1b[6~", row=page_rows)  # Page Down.

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("key", ["\x1b", "\x03"], ids=["escape", "ctrl-c"])
def test_pager_search_abort_keys(toolbar_app, key) -> None:
    """Escape and Ctrl-C abort a search rather than closing the pager.

    While the search field has focus the pager's own close bindings are filtered out,
    so these keys have to reach prompt-toolkit's search bindings instead. Those are
    registered explicitly so that they still work when the main prompt uses Vi mode.
    """
    app, pipe, _ = toolbar_app
    # The pipe sends complete escape sequences; only a bare Escape needs this timer.
    app.main_session.app.ttimeoutlen = 0.01
    lines = [f"row {index:03d}" for index in range(100)]

    def script(keys) -> None:
        keys.press("j", row=1)
        # Typing a search previews it without moving the pager's own cursor.
        keys.press("/row 05", row=1)
        # Aborting restores the row the search started from instead of quitting.
        keys.press(key, row=1)
        # Focus is back on the pager, so ordinary navigation works again.
        keys.press("j", row=2)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_click_in_a_tall_line_is_on_the_character_which_is_shown_there(toolbar_app) -> None:
    """A window is given a tall line from the first row it shows, and says where a click was by what it is given."""
    app, pipe, _ = toolbar_app
    columns = app.main_session.output.get_size().columns

    def script(keys) -> None:
        position = lambda: keys.pager.text.buffer.cursor_position  # noqa: E731
        keys.press("   ", top=(0, 63))
        info = keys.pager.text.window.render_info
        # No more than it shows, since it goes through every character it is given.
        given = sum(len(text) for _, text, *_ in info.ui_content.get_line(0))
        assert given == info.window_height * columns
        keys.press("\x1b[<0;11;6M", row=0, top=(0, 63))
        assert position() == (63 + 5) * columns + 10
        # On the line after a tall one, a click is where it is shown as well.
        keys.press("G", row=2)
        keys.press("\x1b[<0;3;22M", row=2)
        assert position() == 100 * columns + 1 + len("short") + 1 + 2

    drive_pager(app, pipe, "x" * 100 * columns + "\nshort\nlast", chop=False, script=script)


def test_pager_shows_all_the_rows_a_match_in_a_tall_line_is_on(toolbar_app) -> None:
    """A window scrolls a line taller than it is no further than shows the cursor, which is where a match begins."""
    app, pipe, _ = toolbar_app
    size = app.main_session.output.get_size()
    # It begins at the end of a row, and the rest of it is on the next one.
    line = ("x" * (50 * size.columns - 1) + "needle").ljust(90 * size.columns, "x") + "zz" + "x" * 5 * size.columns
    long = "y" * 30 * size.columns

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height

        def shows_needle() -> bool:
            return "needle" in "".join(keys.shown())

        # Down to it, it ends on the last row of the window. It is shown while it is typed, and once it is accepted.
        under = 50 - height + 1
        keys.press("/needle", top=(0, under))
        assert shows_needle()
        keys.press("\n", row=0, top=(0, under))
        assert shows_needle()
        # A match which is shown already moves nothing.
        keys.press("jj", top=(0, under + 2))
        keys.press("n", top=(0, under + 2))
        assert shows_needle()
        # A search which is given up leaves it where it was.
        keys.press("N", row=0, top=(0, under + 2))
        keys.press("/zz", top=(0, 91 - height))
        keys.press("\x1b", row=0, top=(0, under + 2))
        # Up to it, it begins on the first one.
        keys.press(" ", top=(0, under + 2 + height - 1))
        keys.press("N", row=0, top=(0, 49))
        assert shows_needle()
        # It is shown from another line as well.
        keys.press("G", row=2)
        keys.press("?needle\n", row=0)
        assert shows_needle()
        # One with more rows than the window is shown from its start.
        keys.press("g", row=0, top=0)
        keys.press(f"/\x1b[200~{long}\x1b[201~\n", row=2, top=(2, 1))
        # It stays there for every frame after that one.
        drawn = len(keys.states)
        for _ in range(3):
            keys.press("z", row=2)
        assert {top for *_, top in keys.states[drawn:]} == {(2, 1)}

    drive_pager(app, pipe, f"{line}\nrow\n{'x' * size.columns}{long}", chop=False, script=script)


@pytest.mark.parametrize("rows", [1, 2])
def test_pager_scrolls_past_a_line_as_wide_as_a_window_of_a_few_rows(toolbar_app, rows) -> None:
    """Such a line has a row with nothing on it but the space which ends it, a place for the cursor.

    In a window of one row that row was one to scroll to, and a window shows no cursor there, so it went back.
    """
    app, pipe, _ = toolbar_app
    app.main_session.output.size = Size(rows=rows + 2, columns=20)
    lines = ["x" * 20, "second", "y" * 40, "", "fifth", "sixth"]

    def script(keys) -> None:
        assert keys.pager.text.window.render_info.window_height == rows
        seen = [keys.shown()[0]]
        for _ in range(12):
            keys.press("j", column=None)
            if keys.shown()[0] != seen[-1]:
                seen.append(keys.shown()[0])
        assert keys.shown()[-1] == "sixth"
        if rows == 1:
            # Every row with text on it, once. Both rows of the third line look the same.
            assert seen == ["x" * 20, "second", "y" * 20, "", "fifth", "sixth"]
            for expected in ("fifth", "", "y" * 20, "y" * 20, "second", "x" * 20, "x" * 20):
                keys.press("k")
                assert keys.shown() == [expected]

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("editing_mode", [EditingMode.EMACS, EditingMode.VI], ids=["emacs", "vi"])
def test_pager_search_ignores_keys_which_are_not_about_what_is_typed(toolbar_app, editing_mode) -> None:
    """prompt-toolkit clears the screen for Ctrl-L, for which it goes back to the one the pager is to leave as it was.

    Ctrl-O submits what is typed as a prompt's line, and empties the field.
    """
    app, pipe, _ = toolbar_app
    ui = app.main_session.app
    ui.editing_mode = editing_mode
    lines = [f"row {index:03d}" for index in range(100)]

    def script(keys) -> None:
        with (
            mock.patch.object(ui.output, "quit_alternate_screen") as left,
            mock.patch.object(ui.output, "erase_screen") as erased,
        ):
            keys.press("/row 0", row=0, top=0)
            for key in ("\x0c", "\x0f"):
                keys.press(key, row=0, top=0)
                assert keys.pager.search.control.buffer.text == "row 0", repr(key)
            assert not ui.pre_run_callables
            keys.press("50\n", row=50)
            left.assert_not_called()
            erased.assert_not_called()

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("key", ["\x1b", "\x03", "\x07"], ids=["escape", "ctrl-c", "ctrl-g"])
@pytest.mark.parametrize("editing_mode", [EditingMode.EMACS, EditingMode.VI], ids=["emacs", "vi"])
def test_pager_search_does_not_wait_for_a_key_to_insert_as_it_is(toolbar_app, editing_mode, key) -> None:
    """prompt-toolkit inserts the key after Ctrl-Q as a character, and goes on waiting for one when the search is left.

    The pager then took each of its keys but Escape for one to insert, and the next prompt did with its first key.
    """
    app, pipe, _ = toolbar_app
    ui = app.main_session.app
    ui.editing_mode = editing_mode
    lines = [f"row {index:03d}" for index in range(100)]

    def script(keys) -> None:
        try:
            search_and_leave(keys)
        finally:
            # A pager which still waited for a key to insert would not be closed by the one which closes it.
            waiting, ui.quoted_insert = ui.quoted_insert, False
        assert not waiting

    def search_and_leave(keys) -> None:
        for quote in ("\x11", "\x16"):  # Ctrl-Q, and Ctrl-V, which does the same at a prompt in Vi mode.
            keys.press("/row 05", row=0)
            keys.press(quote, row=0)
            assert not ui.quoted_insert, repr(quote)
            assert keys.pager.search.control.buffer.text == "row 05", repr(quote)
            keys.press(key, row=0, top=0)
            assert ui.layout.current_buffer is keys.pager.text.buffer, repr(quote)
        # The pager takes its own keys.
        keys.press("j", row=1)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


def test_pager_search_is_not_given_up_for_an_escape_which_begins_another_key(toolbar_app) -> None:
    """A key pressed with Alt gave up the search, and then did to the text what the key does without Alt."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]

    def script(keys) -> None:
        field = keys.pager.search.control.buffer
        keys.press("/row 0", row=0, top=0)
        # Alt-f, Alt-q, Alt-Left, and Ctrl-A as a terminal with the kitty keyboard protocol sends it.
        for sequence in ("\x1bf", "\x1bq", "\x1b[1;3D", "\x1b[97;5u"):
            keys.press(sequence, row=0, top=0)
            assert not keys.pager.closed.is_set(), repr(sequence)
            assert field.text == "row 0", repr(sequence)
        # A key which arrives with one of them, and after it, is typed.
        keys.press("\x1bf5", row=0, top=29)
        assert field.text == "row 05"
        keys.press("0\n", row=50)
        # Escape gives the search up, and a key pressed with Alt right after it is then none of the pager's.
        keys.press("g/row 07", row=0)
        keys.press("\x1b\x1bq", row=0, top=0)
        assert not keys.pager.closed.is_set()
        assert field.text == ""
        keys.press("j", row=1)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_search_goes_to_the_match_which_was_shown_while_it_was_typed(toolbar_app, chop) -> None:
    """The match shown for what is typed so far was found by prompt-toolkit, which finds a text again inside a match."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d} " + "x" * 200 for index in range(100)]
    half = 40
    lines[0] = "x" * (half - 2) + "anana more text"
    lines[60] = "an ana"
    lines[99] = "aaa"

    def script(keys) -> None:
        def shown() -> tuple[int, int, int]:
            info = keys.pager.text.window.render_info
            cursor = getattr(info.ui_content, "source_cursor", info.ui_content.cursor_position)
            return cursor.y, cursor.x, info.vertical_scroll

        async def read(row: int) -> tuple[tuple[int, int, int], list[tuple[str, str]]]:
            return shown(), by_character(keys.pager.text.window.render_info.ui_content.get_line(row))

        def typed_and_accepted(search: str, match: tuple[int, int]) -> None:
            keys.press(search, column=None)
            # Read this on the display's own thread, which is between two frames then. The pager forgets what is typed for
            # a moment while it draws one, and a line which is read just then has no match marked.
            previewed, line = asyncio.run_coroutine_threadsafe(read(match[0]), app.main_session.app.loop).result(timeout=10)
            # The match which is shown is marked apart from any other.
            current = "".join(char for style, char in line if "class:incsearch.current" in style)
            assert (previewed[:2], current) == (match, search[1:])
            keys.press("\n", row=match[0], column=None)
            assert shown() == previewed

        if chop:
            # The first match starts left of the window, and the text is in it again past the edge.
            keys.press("\x1b[C", row=0, column=half)
            assert keys.pager.text.buffer.cursor_position == half
            typed_and_accepted("/ana", (60, 3))
        else:
            typed_and_accepted("/ana", (0, half - 2))
        # The match which the cursor is at is the one found.
        typed_and_accepted("/ana", (60, 3) if chop else (0, half - 2))
        keys.press("G", row=99, column=None)
        typed_and_accepted("?aa", (99, 0))

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("chop", [False, True])
@pytest.mark.parametrize("key", ["\x1b", "\x03", "\x07"], ids=["escape", "ctrl-c", "ctrl-g"])
def test_pager_search_which_is_given_up_leaves_the_text_where_it_was_shown(toolbar_app, chop, key) -> None:
    """A match is shown while a search is typed, which scrolls the window to it. Given up, the search scrolled nothing.

    Only the hidden cursor went back, and the window no further than to show it.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        top = 5 * (height - 1)
        for page in range(1, 6):
            keys.press(" ", top=page * (height - 1))
        # A match above the window, and one below it.
        keys.press("?row 010", top=10)
        keys.press(key, top=top)
        keys.press("/row 250", top=250 - height + 1)
        keys.press(key, top=top)
        # The same once a match has been gone to, and from the middle of the window which shows it.
        keys.press("/row 150\n", row=150, top=150 - height + 1)
        keys.press("?row 010", top=10)
        keys.press(key, row=150, top=150 - height + 1)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


def test_pager_search_which_is_given_up_leaves_chopped_lines_scrolled_sideways_as_they_were(toolbar_app) -> None:
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d} " + "x" * 192 for index in range(100)]
    lines[50] = lines[50][:150] + "needle" + lines[50][156:]

    def script(keys) -> None:
        half = keys.pager.text.window.render_info.window_width // 2
        keys.press("\x1b[C", top=0, column=half)
        keys.press("/row 050", top=50 - 21, column=0)
        keys.press("\x03", top=0, column=half)
        keys.press("/needle", top=50 - 21, column=157 - 2 * half)
        keys.press("\x03", top=0, column=half)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_search_which_finds_nothing_leaves_the_text_where_it_was_shown(toolbar_app, chop) -> None:
    """What is typed first can match, and be shown, before the rest of it is typed and nothing does."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        top = 5 * (height - 1)
        for page in range(1, 6):
            keys.press(" ", top=page * (height - 1))
        keys.press("?row 010", top=10)
        keys.press("x\n", row=top, top=top)
        # One which finds the match the cursor is at has nowhere to go either.
        keys.press("/row 150\n", row=150, top=150 - height + 1)
        keys.press("k", top=150 - height)
        keys.press("j", top=150 - height + 1)
        keys.press("?row 010", top=10)
        keys.press("\x15" + f"row {150 - height + 1:03d}\n", row=150 - height + 1, top=150 - height + 1)

    drive_pager(app, pipe, "\n".join(lines), chop=chop, script=script)


@pytest.mark.parametrize("key", ["\x1b[A", "\x1b[B", "\x12", "\x13"], ids=["up", "down", "ctrl-r", "ctrl-s"])
def test_pager_search_which_is_being_typed_goes_to_no_other_match(toolbar_app, key) -> None:
    """prompt-toolkit has keys which go to the next match and the last one while a search is typed.

    They move the cursor there and then, and say which way the search goes. Neither is undone by giving the
    search up, and a search which was begun forwards then went on backwards.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(300)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        keys.press("/row 1", row=0, top=100 - height + 1)
        for _ in range(3):
            keys.press(key, row=0, top=100 - height + 1)
        keys.press("\x03", row=0, top=0)
        # Nothing has been searched for.
        keys.press("n", row=0, top=0)
        keys.press("/row 1", row=0, top=100 - height + 1)
        keys.press(key, row=0, top=100 - height + 1)
        keys.press("\n", row=100, top=100 - height + 1)
        keys.press("n", row=101)
        keys.press("N", row=100)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("key", ["\x1b", "\x03", "\x07"], ids=["escape", "ctrl-c", "ctrl-g"])
def test_pager_search_which_is_given_up_changes_nothing_about_the_last_one(toolbar_app, key) -> None:
    """The next match is still looked for the way the last search went, and from the match it found."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]

    def script(keys) -> None:
        keys.press("/row 05\n", row=50)
        keys.press("n", row=51)
        # A search the other way, given up before anything is typed and after.
        keys.press("?")
        keys.press(key, row=51)
        keys.press("n", row=52)
        keys.press("?row 09")
        keys.press(key, row=52)
        keys.press("n", row=53)
        keys.press("N", row=52)
        # Scrolling moves the hidden cursor while the match stays in the window, and it is the match which counts.
        top = keys.pager.text.window.vertical_scroll
        for rows in range(1, 4):
            keys.press("j", top=top + rows)
        assert keys.pager.text.buffer.document.cursor_position_row < 50
        keys.press("/")
        keys.press(key)
        keys.press("n", row=53)
        # A search which is accepted does change the way the next match is looked for.
        keys.press("?row 05\n", row=52)
        keys.press("n", row=51)
        keys.press("N", row=52)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize("key", ["n", "N"])
def test_pager_looks_for_no_match_before_anything_has_been_searched_for(toolbar_app, key) -> None:
    """There is nothing to look for again, which is not the same as looking for nothing: that is found everywhere."""
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d}" for index in range(100)]

    def script(keys) -> None:
        height = keys.pager.text.window.render_info.window_height
        keys.press("G", row=99, top=100 - height)
        keys.press(key, row=99, top=100 - height)
        assert keys.pager.text.buffer.cursor_position == len(keys.pager.text.buffer.text)
        keys.press("k", top=99 - height)
        keys.press(key, top=99 - height)
        keys.press("g", row=0, top=0)
        keys.press(key, row=0, top=0)
        keys.press("j", row=1, top=1)
        # A search which was given up was not for anything either.
        keys.press("/row 05")
        keys.press("\x03", row=1, top=1)
        keys.press(key, row=1, top=1)

    drive_pager(app, pipe, "\n".join(lines), chop=False, script=script)


@pytest.mark.parametrize(
    "key",
    [
        "\x1b",
        "\x03",
        "q",
        "\x1b\x1b",
        "\x1b\x1b\x1b",
        "/row\x1b\x1b",
        "\x1b\x1b[5;1R",
        "\x1b\x1bq",
        "\x1b[1;3Dq",
        "\x1bvq",
    ],
    ids=[
        "escape",
        "ctrl-c",
        "q",
        "escape twice",
        "escape three times",
        "escape twice in a search",
        "escape and a report from the terminal",
        "escape and a key pressed with alt",
        "alt-left and q",
        "alt-v and q",
    ],
)
def test_pager_close_keys(toolbar_app, monkeypatch, key) -> None:
    """Each close key ends the pager without leaving the keystroke for the next prompt.

    Escape is bound eagerly, and it is also the first byte of every arrow and page
    key. Closing on a bare Escape must therefore not come at the cost of the escape
    sequences that arrive with more bytes behind them.

    What arrives with an Escape is not always a key it begins. A reader in a hurry presses it
    twice, and the terminal can say where its cursor is at any time, which is not thrown away.
    """
    app, pipe, _ = toolbar_app
    # The pipe sends complete escape sequences; only a bare Escape needs this timer.
    app.main_session.app.ttimeoutlen = 0.01
    entered = threading.Event()
    closed = threading.Event()
    reported = threading.Event()
    monkeypatch.setattr(app.main_session.app.renderer, "report_absolute_cursor_row", lambda _row: reported.set())

    def observe(ui) -> None:
        if ui.full_screen:
            entered.set()

    def interact() -> None:
        assert wait_for_pager(entered, closed.is_set), "pager never opened"
        # Scroll first, so the pager is known to be reading keys before the close key.
        send_keys(app, pipe, "j")
        send_keys(app, pipe, key)
        if not closed.wait(5):
            # Rescue the blocked main thread so this fails as an assertion, not a hang.
            # An Escape which prompt-toolkit still holds takes the first key for one pressed with Alt.
            send_keys(app, pipe, "qq")
            raise AssertionError(f"{key!r} did not close the pager")

    app.main_session.app.after_render += observe
    with ThreadPoolExecutor() as executor:
        interaction = executor.submit(interact)
        try:
            with app._command_toolbar_context():
                app._command_toolbar.page("\n".join(f"row {index:03d}" for index in range(200)), chop=False)
                closed.set()
                assert not key.endswith("R") or reported.wait(5)
        finally:
            closed.set()
        interaction.result(timeout=10)
    # Nothing is held back either, to come with the next key which is typed.
    assert pipe.flush_keys() == []
    assert get_typeahead(pipe) == []


def test_pager_is_not_closed_by_an_escape_which_begins_another_key(toolbar_app) -> None:
    """A terminal sends Escape before a key pressed with Alt, and to begin a key which prompt-toolkit has no name for.

    The pager has no use for either. Closed by the Escape, it left the rest for the next prompt to take as typed.
    """
    app, pipe, _ = toolbar_app
    lines = [f"row {index:03d} " + "col " * 40 for index in range(100)]

    def script(keys) -> None:
        info = keys.pager.text.window.render_info
        half, page = info.window_width // 2, info.window_height - 1
        # Scrolled down and to the right, so that a key which scrolled back either way would show.
        keys.press("\x1b[C", top=0, column=half)
        keys.press(" ", top=page, column=half)
        # Alt-v, Alt-q, Alt-Left, and Ctrl-A as a terminal with the kitty keyboard protocol sends it,
        # which ends in the letter the pager goes back half a page by. Then a key which the terminal
        # says is a function key, which prompt-toolkit has no name for.
        sequences = ("\x1bv", "\x1bq", "\x1b[1;3D", "\x1b[97;5u", "\x1bOu")
        for sequence in sequences:
            keys.press(sequence, top=page, column=half)
            assert not keys.pager.closed.is_set(), repr(sequence)
        # A key which arrives with one of them, and after it, is none of what the Escape began.
        for rows, sequence in enumerate(sequences, start=1):
            keys.press(sequence + "j", top=page + rows, column=half)
            assert not keys.pager.closed.is_set(), repr(sequence)
        keys.press("\x1b[1;3D\x1b[D", top=page + len(sequences), column=0)

    drive_pager(app, pipe, "\n".join(lines), chop=True, script=script)


@pytest.mark.parametrize(
    ("data", "after", "expected"),
    [
        ("\x1b", "", (0, True)),
        ("\x1b", "v", (1, False)),
        ("\x1b", "vj", (1, False)),
        # A control sequence: its parameters, and the character which ends it.
        ("\x1b", "[97;5uj", (6, False)),
        ("\x1b", "[97;5", (5, False)),
        ("\x1b", "[ q", (3, False)),
        ("\x1b", "Oxj", (2, False)),
        ("\x1b", "O", (1, False)),
        # One which prompt-toolkit has a name for comes as Escape and the key, which was given none of what was read.
        ("\x1b[1;3D", ["", "q"], (1, False)),
        ("\x1b[1;3D", [], (0, False)),
        # The Windows console says that Alt was held down, and prompt-toolkit makes an Escape of that.
        ("", "vj", (1, False)),
        ("", "", (0, False)),
        # Escape, and Escape again in a hurry, with what the second one began.
        ("\x1b", ["\x1b"], (1, True)),
        ("\x1b", ["\x1b", "q", "j"], (2, True)),
        ("\x1b", ["\x1b[1;3D", "", "j"], (2, True)),
    ],
)
def test_pager_tells_what_an_escape_began_from_what_arrived_with_it(data, after, expected) -> None:
    presses = [KeyPress(Keys.Escape if text.startswith("\x1b") else text or Keys.Left, text) for text in after]
    assert _keys_begun_by_escape(data, presses) == expected


# The keys the pager has a use for, or which the application showing it has: Ctrl-Z is the toolbar's.
PAGER_KEYS = frozenset(
    {
        *"q fbdujklhgG/?nN",
        Keys.Escape,
        Keys.ControlC,
        Keys.PageDown,
        Keys.PageUp,
        Keys.ControlF,
        Keys.ControlB,
        Keys.ControlD,
        Keys.ControlU,
        Keys.Down,
        Keys.Up,
        Keys.Right,
        Keys.Left,
        Keys.ControlM,
        Keys.ControlJ,
        Keys.Home,
        Keys.End,
        Keys.ControlZ,
    }
)
# What the terminal reports and what the mouse does, which are prompt-toolkit's to handle.
NOT_TYPED = frozenset(
    {Keys.CPRResponse, Keys.Vt100MouseEvent, Keys.WindowsMouseEvent, Keys.ScrollUp, Keys.ScrollDown, Keys.SIGINT, Keys.Ignore}
)


def test_pager_ignores_every_key_which_prompt_toolkit_binds_for_a_text(toolbar_app) -> None:
    """A key the pager has no use for does nothing, though prompt-toolkit has a use for it in a text.

    prompt-toolkit's own bindings stay in effect whatever bindings an application is given, and
    one of them for a key is preferred to a binding for any key. They edit the text, move its
    cursor, select some of it, submit it and clear the screen.
    """
    app, pipe, _ = toolbar_app
    ui = app.main_session.app
    defaults = [*load_key_bindings().bindings, *load_page_navigation_bindings().bindings]
    sequences = sorted(
        {binding.keys for binding in defaults if not (PAGER_KEYS | NOT_TYPED).intersection(binding.keys)},
        key=str,
    )
    assert (Keys.ControlO,) in sequences
    assert (Keys.ControlX, Keys.ControlX) in sequences
    text = "\n".join(f"row {index:03d} " + "col " * 40 for index in range(100))

    def script(keys) -> None:
        pager = keys.pager
        buffer = pager.text.buffer
        window = pager.text.window
        keys.press("j", row=1)
        cleared = []

        def state() -> tuple:
            return (
                buffer.text,
                buffer.cursor_position,
                buffer.selection_state,
                (window.vertical_scroll, pager._control.first_column),
                ui.layout.current_buffer is buffer,
                ui.quoted_insert,
                ui.key_processor.arg,
                ui.emacs_state.is_recording,
                len(cleared),
                pager.closed.is_set(),
            )

        def press_them_all() -> list:
            acted = []
            # The filters of the bindings ask about the application of the context they are evaluated in,
            # and the context of a call made from this thread is this thread's, which has none.
            with set_app(ui):
                for sequence in sequences:
                    before = state()
                    ui.key_processor.feed_multiple(
                        [
                            KeyPress(key, "") if isinstance(key, Keys) and key is not Keys.Any else KeyPress("x")
                            for key in sequence
                        ]
                    )
                    ui.key_processor.process_keys()
                    if state() != before:
                        acted.append(sequence)
            return acted

        done = Future()

        def run() -> None:
            try:
                done.set_result(press_them_all())
            except BaseException as exc:  # noqa: BLE001
                done.set_exception(exc)

        try:
            with mock.patch.object(ui.renderer, "clear", side_effect=lambda: cleared.append(True)):
                ui.loop.call_soon_threadsafe(run)
                assert done.result(timeout=10) == []
            # The pager still takes its own keys.
            keys.press("j", row=2)
        except BaseException:
            # A key which did something can have left the pager where the key which closes it does not.
            ui.loop.call_soon_threadsafe(pager.on_close)
            raise

    drive_pager(app, pipe, text, chop=True, script=script)


def test_pager_leaves_what_the_terminal_reports_to_prompt_toolkit(toolbar_app) -> None:
    """Where the cursor is and what the mouse wheel did come as keys, which are not the reader's.

    The terminal can answer after the pager has opened a question it was asked before. The
    application waits for the answer when it ends, and says the terminal gave none.
    """
    app, pipe, _ = toolbar_app
    ui = app.main_session.app
    reported = threading.Event()
    text = "\n".join(f"row {index:03d}" for index in range(100))

    def script(keys) -> None:
        with mock.patch.object(ui.renderer, "report_absolute_cursor_row", side_effect=lambda _row: reported.set()) as report:
            send_keys(app, pipe, "\x1b[5;1R")
            assert reported.wait(5)
        report.assert_called_once_with(5)

        def turn(wheel) -> None:
            with set_app(ui):
                ui.key_processor.feed(KeyPress(wheel, ""))
                ui.key_processor.process_keys()

        # prompt-toolkit turns the wheel into the arrow keys, which the pager scrolls by.
        for wheel, row in ((Keys.ScrollDown, 1), (Keys.ScrollDown, 2), (Keys.ScrollUp, 1)):
            ui.loop.call_soon_threadsafe(turn, wheel)
            deadline = time.monotonic() + 5
            while keys.pager.text.buffer.document.cursor_position_row != row:
                assert time.monotonic() < deadline, f"{wheel} did not scroll to row {row}"
                time.sleep(0.01)

    drive_pager(app, pipe, text, chop=False, script=script)


@pytest.mark.parametrize("chop", [False, True])
def test_pager_keeps_its_text_and_selects_none_of_it(toolbar_app, chop) -> None:
    app, pipe, _ = toolbar_app
    text = "\n".join(f"row {index:03d}" for index in range(100))

    def script(keys) -> None:
        buffer = keys.pager.text.buffer
        keys.press("\x0f", row=0)  # Ctrl-O, which submits the text of a prompt and empties it.
        assert buffer.text == text
        keys.press("\x1b[1;2B", row=0)  # Shift and the down arrow, which selects text.
        keys.press("\x00", row=0)  # Ctrl-Space, which starts a selection.
        keys.press("j", row=1)
        assert buffer.selection_state is None
        assert buffer.text == text

    drive_pager(app, pipe, text, chop=chop, script=script)


def test_pager_text_is_not_emptied_by_being_submitted() -> None:
    """The pager shows a text. Whatever submits it, as Enter does a prompt's, leaves it to be read."""
    pager = Pager("row\n" * 100, chop=False)
    text = pager.text.buffer.text
    assert text.count("row") == 100
    pager.text.buffer.validate_and_handle()
    assert pager.text.buffer.text == text
