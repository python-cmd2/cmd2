"""A pager view hosted by the main prompt-toolkit application."""

import re
import threading
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import lru_cache, partial
from itertools import accumulate
from operator import itemgetter
from typing import TYPE_CHECKING

from prompt_toolkit.application import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import has_focus, is_searching, to_filter
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.formatted_text.base import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Window
from prompt_toolkit.layout.containers import ConditionalContainer, WindowRenderInfo
from prompt_toolkit.layout.controls import (
    BufferControl,
    FormattedTextControl,
    GetLinePrefixCallable,
    SearchBufferControl,
    UIContent,
)
from prompt_toolkit.layout.screen import Char
from prompt_toolkit.mouse_events import MouseEvent
from prompt_toolkit.output.vt100 import BG_ANSI_COLORS, FG_ANSI_COLORS
from prompt_toolkit.search import SearchDirection, start_search, stop_search
from prompt_toolkit.selection import PasteMode
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import SearchToolbar, TextArea

from .styles import Cmd2Style

if TYPE_CHECKING:
    from prompt_toolkit.key_binding.key_bindings import NotImplementedOrNone

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# A sequence which begins a hyperlink, or ends one. Nothing in it can be taken for another by a terminal.
_LINK_RE = re.compile(r"(\x1b\]8;[^\x00-\x1f\x7f-\x9f]*(?:\x07|\x1b\\))")
# A sequence which sets the style of the text after it. It begins with characters which can
# be searched for quickly, which matters in a text with one or more of these on every line.
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
# The same, with a group for one which only sets the color of the text, and another for one which only sets the color
# behind it. Nothing is left of what one of those set after another of its kind.
_SGR_OR_COLOR_RE = re.compile(
    r"\x1b\[(?:"
    r"(?:3[0-79]|9[0-7]|38;(?:5;|2;[0-9]+;[0-9]+;)[0-9]+)(m)"
    r"|(?:4[0-79]|10[0-7]|48;(?:5;|2;[0-9]+;[0-9]+;)[0-9]+)(m)"
    r"|[0-9;]*m)"
)
# Every other escape. prompt-toolkit's ANSI parser takes them out of the text as well, but it ends a control sequence
# at the first character which is in none that sets a style, and leaves the rest of it in the text.
_OTHER_ESCAPE_RE = re.compile(
    # A style sequence which begins with the one-character introducer.
    r"\x9b(?P<style>[0-9;]*m)"
    # Cursor forward, by the first of its parameters.
    r"|(?:\x1b\[|\x9b)(?P<forward>[0-9]*)[0-9;]*C"
    # Any other control sequence: its parameters, what is between them and its end, and that. Any character which can
    # be in none is taken for the end, and the text can end in the middle of one.
    r"|(?!\x1b\[[0-9;]*m)(?:\x1b\[|\x9b)[0-?]*[ -/]*[^0-?]?"
    # An escape which begins no control sequence, and the character after it, or those up to its end.
    r"|\x1b(?:[ -/]+[0-~]|[^\[]|\Z)"
    # Readline's zero-width markers and what is between them.
    r"|\x01[^\x02]*(?:\x02|\Z)"
)
_RESETS = ("\x1b[0m", "\x1b[m")
# A color, in a style which prompt-toolkit's parser makes, with more digits than the six of any there is.
_WRONG_COLOR_RE = re.compile(r"(?:bg:)?#[0-9a-f]{7,} ?")
# What sets each style which is not a color, by the name prompt-toolkit's parser gives it.
_STYLE_CODES = {"bold": 1, "dim": 2, "italic": 3, "underline": 4, "blink": 5, "reverse": 7, "hidden": 8, "strike": 9}
# What the last column shows of a chopped line which goes on right of the window, as less does.
_LINE_CONTINUES = ">"
# How many bytes, about, the fragments take which are kept of lines already shown, and how many each one takes
# besides its text. A screen of chopped lines takes far fewer, and so do all but the longest wrapped ones.
_PARSED_SIZE = 1 << 24
_FRAGMENT_SIZE = 128
# How many lines keep the rows they wrap onto.
_MEASURED_LINES = 1024
# How many characters apart the ones are which a line of them of any width keeps the columns before.
_WIDTH_STRIDE = 1 << 10
# How many lines keep where their matches are. A line can have as many as it has characters.
_SEARCHED_LINES = 256
# How many characters apart, at least, the lines are which the style they start in is kept for. The style
# of any other line is found by reading the text from the nearest of them before it.
_STYLE_STRIDE = 1 << 16
# How many characters apart, at least, the places in a line are which the style in effect there is kept for. Those
# of the sequences which set the styles count.
_STYLED_STRIDE = 1 << 10
# How long the sequences which set a style can be before one is kept which sets it alone. They only get long
# in a text which sets styles and never resets them.
_STYLE_LIMIT = 1 << 7
# How many characters apart, about, the places in a line are which its matches are looked for from.
_MATCH_STRIDE = 1 << 8

# Characters which all take a column: those of Latin, Greek and Cyrillic, punctuation, and what boxes are drawn with.
_NARROW = " -~\xa0-\xac\xae-\u02ff\u0370-\u0377\u0391-\u03a1\u03a3-\u0482\u048a-\u052f\u2010-\u2027\u2500-\u25fc"
# Characters which all take two: those of Chinese, Japanese and Korean, and their punctuation.
_WIDE = "\u3001-\u3029\u3041-\u3096\u30a0-\u30ff\u4e00-\u9fff\uac00-\ud7a3\uff01-\uff60"
_EVEN_RE = re.compile(f"[{_NARROW}{_WIDE}]*")
_WIDE_RE = re.compile(f"[{_WIDE}]+")
# A character and the one after it which asks for it to be drawn as an emoji. Some terminals then draw one which takes
# a column on two, and others do not, as prompt-toolkit does not.
_AS_EMOJI_RE = re.compile(".\ufe0f")
# The same for the ones which do something to a terminal, but for the ones which lay out lines and the one which
# begins the sequences which set a style.
_WRITTEN_AS = {
    ord(char): drawn for char, drawn in Char.display_mappings.items() if not char.isprintable() and char not in "\t\n\x1b\xa0"
}
# What the terminal reports and what the mouse does, which come as keys and are prompt-toolkit's to handle.
_NOT_TYPED = frozenset({Keys.CPRResponse, Keys.Vt100MouseEvent, Keys.WindowsMouseEvent, Keys.ScrollUp, Keys.ScrollDown})


def _other_escape(match: re.Match[str]) -> str:
    """Return what is left in the text for an escape which is none that sets a style, as that is written otherwise."""
    if match["style"] is not None:
        return "\x1b[" + match["style"]
    # Cursor forward is written as that many spaces.
    return " " * min(int(match["forward"] or 0), 9999)


def writable(text: str, *, styled: bool) -> str:
    """Return captured output which can be written to a terminal, and has no other effect there than to be shown.

    It is what a Pager shows, as text which keeps its styles and its hyperlinks. Any other sequence can clear
    the screen or move the cursor, as can some characters, which are written as a window draws them.

    :param text: the output
    :param styled: whether to keep styles and hyperlinks, which a console can be too old to know
    """
    # Every second part is a sequence for a hyperlink.
    parts = _LINK_RE.split(text)
    if not styled:
        parts[1::2] = [""] * (len(parts) // 2)
    for at in range(0, len(parts), 2):
        with_styles, plain = _parsed_escapes(_OSC_RE.sub("", parts[at]))
        parts[at] = (with_styles if styled else plain).translate(_WRITTEN_AS)
    return "".join(parts)


def _styled_and_plain(text: str) -> tuple[str, str]:
    """Return captured output with no escapes but those which set styles, and with none at all.

    Both drop the trailing newline which ends the last line.
    """
    # prompt-toolkit's ANSI parser does not handle OSC sequences, including Rich
    # hyperlinks. Remove their metadata while retaining visible text and SGR styles.
    return _parsed_escapes(_OSC_RE.sub("", text).removesuffix("\n"))


def _parsed_escapes(text: str) -> tuple[str, str]:
    """Return text with what prompt-toolkit's parser leaves of its escapes which set no style, and with no escapes."""
    plain = _SGR_RE.sub("", text)
    if "\x1b" in plain or "\x9b" in plain or "\x01" in plain:
        # Rare, and slow to look for, so not looked for until there is one.
        text = _OTHER_ESCAPE_RE.sub(_other_escape, text)
        plain = _SGR_RE.sub("", text)
    return text, plain


def _keys_begun_by_escape(data: str, after: Sequence[KeyPress]) -> tuple[int, bool]:
    """Return how many of the keys which arrived after an Escape it began, and whether it was pressed for itself.

    A terminal sends Escape for the key itself. It also sends it before a key which is pressed with Alt, and
    to begin a key which prompt-toolkit has no name for, whose other characters then come as keys of their
    own. What an Escape begins arrives with it, and so can keys which it did not begin: several can be
    read from a terminal at once.

    :param data: what was read from the terminal for the Escape
    :param after: the keys which were typed, in the order they arrived, that are still to be handled
    :return: how many of those keys are no keys of their own, and whether the Escape key itself was pressed
    """
    if data != "\x1b":
        if data:
            # A key which prompt-toolkit has a name for, as Alt-Left. It comes as Escape and the key, and
            # all of what was read for the two is given as the Escape's.
            count = 0
            while count < len(after) and not after[count].data:
                count += 1
            return count, False
        # The Windows console says that Alt was held down, and prompt-toolkit makes an Escape of that.
        return min(1, len(after)), False
    if not after:
        return 0, True
    first = after[0]
    if first.key == Keys.Escape:
        # Pressed again by a reader in a hurry. The second one is not kept for the next prompt, and neither is
        # what it began.
        return 1 + _keys_begun_by_escape(first.data, after[1:])[0], True
    if first.data == "[":
        # A control sequence: any number of parameters, and then one character which ends it.
        count = 1
        while count < len(after) and len(after[count].data) == 1 and " " <= after[count].data <= "?":
            count += 1
        return min(count + 1, len(after)), False
    if first.data == "O":
        # A function key is this and one more character.
        return min(2, len(after)), False
    # A key pressed with Alt.
    return 1, False


class _Character(str):
    """A character and the marks on it, which a window takes for one and draws in one place.

    A window draws a character which takes no column by adding it to the one before. It does that for none which
    comes after the last column of a row, and so leaves out the marks on the character there.
    """

    __slots__ = ()

    def __iter__(self) -> Iterator[str]:
        """Return all of it, and then nothing for each mark, since a window counts what it is given to place a click."""
        yield str(self)
        for _ in range(len(self) - 1):
            yield ""


def _draw_marks(fragments: StyleAndTextTuples, line: str, start: int, ends: Iterable[int]) -> StyleAndTextTuples:
    """Return fragments with the marks drawn which are on the last character of a row.

    :param fragments: some of a line
    :param line: the line
    :param start: the first character of it in the fragments
    :param ends: the character after the last one of each row, in order
    """
    for end in ends:
        first = end - 1
        while first > start and _char_width(line[first]) == 0:
            first -= 1
        # A window draws some characters as several others, which is only done for one on its own.
        if first == end - 1 or line[first] in Char.display_mappings:
            continue
        drawn: StyleAndTextTuples = []
        at = start
        for style, text, *_ in fragments:
            before, after = text[: max(0, first - at)], text[max(0, end - at) :]
            if before == text or after == text:
                drawn.append((style, text))
            else:
                if before:
                    drawn.append((style, before))
                if at <= first:
                    drawn.append((style, _Character(line[first:end])))
                if after:
                    drawn.append((style, after))
            at += len(text)
        fragments = drawn
    return fragments


def _mark(fragments: StyleAndTextTuples, marks: Iterable[tuple[int, int, str]]) -> StyleAndTextTuples:
    """Return fragments with a style added to some of their characters.

    prompt-toolkit makes a fragment of each character of a line to do this. A line can have a great many
    characters, and few of them are marked, so here the fragments are only divided where a mark begins or ends.

    :param fragments: what to mark
    :param marks: the first character of each mark, the one after its last, and the style it adds. They are in
                  order, and none overlaps another.
    """
    marked: StyleAndTextTuples = []
    rest = iter(marks)
    mark = next(rest, None)
    at = 0
    for style, text, *_ in fragments:
        end = at + len(text)
        begin = at
        while at < end:
            while mark is not None and mark[1] <= at:
                mark = next(rest, None)
            if mark is None or mark[0] >= end:
                stop, added = end, ""
            elif mark[0] > at:
                stop, added = mark[0], ""
            else:
                stop, added = min(mark[1], end), mark[2]
            marked.append((style + added, text[at - begin : stop - begin]))
            at = stop
    return marked


def text_columns(columns: int) -> int:
    """Return how many columns of a line a Pager shows on one row of a window.

    That is one fewer than the window has. prompt-toolkit ends every line of a buffer with a
    space, as a place for the cursor after it. A line as wide as the window wraps for that
    space alone, which leaves an empty row under it. Chopped, it scrolls a column sideways
    once the cursor is at its end.

    :param columns: how many columns the window has
    """
    return max(1, columns - 1)


def _char_width(char: str) -> int:
    """Return how many columns a window draws a character on.

    A terminal gives a control character no column. A window draws one as two characters or more, such as ^@.
    """
    return get_cwidth(Char.display_mappings.get(char, char))


class _CharWidths(dict[str, int]):
    """How many columns a window draws each character on which has been asked about."""

    def __missing__(self, char: str) -> int:
        """Measure a character the first time it is asked about."""
        self[char] = width = _char_width(char)
        return width


_CHAR_WIDTHS = _CharWidths()


def _width(text: str) -> int:
    """Return how many columns a window draws a text on."""
    # Every character of most text takes a column, which is much quicker to find out than to add them all up.
    if text.isascii() and text.isprintable():
        return len(text)
    # So it is to count the ones which take two, in a text where every other takes one.
    if _EVEN_RE.fullmatch(text):
        return 2 * len(text) - len(_WIDE_RE.sub("", text))
    return sum(map(_CHAR_WIDTHS.__getitem__, text))


class _Columns:
    """Where the characters of a line are, by the columns a window draws them on.

    The widths of all the characters before a place have to be added up to tell. A line can have a great many,
    and is asked about for every key which scrolls it sideways. So the sum is kept for a character every so often,
    down to the furthest one asked about, and only the ones between two of those are added up again.
    """

    def __init__(self, line: str) -> None:
        """Measure a line, as far as it is asked about."""
        self._line = line
        # Every character of most lines takes a column, which is much quicker to find out than to add them all up.
        self.simple = line.isascii() and line.isprintable()
        # How many columns are before each character which that is kept for.
        self._before = array("Q", [0])

    def _measure_next(self) -> bool:
        """Add up the widths down to the next character to keep the sum for, and return whether there is one."""
        start = (len(self._before) - 1) * _WIDTH_STRIDE
        if start + _WIDTH_STRIDE > len(self._line):
            return False
        self._before.append(self._before[-1] + _width(self._line[start : start + _WIDTH_STRIDE]))
        return True

    def before(self, column: int) -> int:
        """Return how many columns of a window are before a character of the line, or before its end."""
        if self.simple:
            return column
        kept = column // _WIDTH_STRIDE
        while len(self._before) <= kept:
            self._measure_next()
        return self._before[kept] + _width(self._line[kept * _WIDTH_STRIDE : column])

    def at(self, width: int) -> int:
        """Return the first character which has that many columns of a window before it, or more, or the line's end."""
        if self.simple:
            return min(width, len(self._line))
        while self._before[-1] < width and self._measure_next():
            pass
        kept = max(0, bisect_left(self._before, width) - 1)
        used = self._before[kept]
        for column in range(kept * _WIDTH_STRIDE, len(self._line)):
            if used >= width:
                return column
            used += _char_width(self._line[column])
        return len(self._line)


class _Matches:
    """Where the matches of a text are in a line.

    A match begins after the end of the one before, so which ones there are depends on all before them, back to the
    start of the line. A line can have a great many. So a place which no match goes across is kept every so often,
    down to the furthest one asked about, and the matches after it are looked for from there.
    """

    def __init__(self, pattern: re.Pattern[str], length: int, line: str, runs: re.Pattern[str] | None) -> None:
        """Look for matches in a line, as far as it is asked about.

        :param pattern: what finds the text
        :param length: how long the text is
        :param line: the line
        :param runs: what finds each run of matches with nothing between them, if the text can be found again inside
                     a match of it, or None if it cannot
        """
        self._pattern = pattern
        self._length = length
        self._line = line
        self._runs = runs
        self._places = array("Q", [0])

    def _nearest_place(self, position: int) -> int:
        """Return which of the places is the last one that is no further on than a character. There is one after it."""
        while self._places[-1] <= position:
            last = self._places[-1]
            following = last + _MATCH_STRIDE
            if self._runs is not None:
                # Only then do the matches after a place in the middle of one depend on whether that one is a match.
                # A line can be nothing but matches, and only where the last of them ends is needed.
                for run in self._runs.finditer(self._line, last, following + self._length - 1):
                    following = max(following, run.end())
            self._places.append(following)
        return bisect_right(self._places, position) - 1

    def between(self, start: int, stop: int) -> Iterator[int]:
        """Return where the matches begin which some of the line has any of.

        :param start: the first character of that part of the line
        :param stop: the character after the last one of it
        """
        place = self._places[self._nearest_place(max(0, start - self._length + 1))]
        for match in self._pattern.finditer(self._line, place, stop + self._length - 1):
            if match.end() > start:
                yield match.start()

    def last_before(self, stop: int) -> int | None:
        """Return where the last match begins which ends no further on than a character, or None if there is none."""
        for nearest in range(self._nearest_place(stop), -1, -1):
            last = None
            following = self._places[nearest + 1] + self._length - 1
            for match in self._pattern.finditer(self._line, self._places[nearest], min(stop, following)):
                last = match.start()
            if last is not None:
                return last
        return None


def _row_starts(text: str, width: int) -> Sequence[int]:
    """Return the column each row of a wrapped line starts at, as a window draws it.

    A character which does not fit in what is left of a row goes to the next one. So a character two
    columns wide leaves the last column of a row empty, and a line of them takes more rows than its
    width divided by the window's, which is what prompt-toolkit takes a line's height for.

    :param text: the line, with the space prompt-toolkit ends it with if it is a line of a buffer
    :param width: how many columns the window has; one with none is measured as one with a column
    """
    width = max(1, width)
    if text.isascii() and text.isprintable():
        # Every character takes a column.
        return range(0, max(1, len(text)), width)
    # A list takes several times as much memory, and a long line has a great many rows.
    starts = array("Q", [0])
    used = 0
    for column, char in enumerate(text):
        size = _char_width(char)
        if used + size > width:
            starts.append(column)
            used = 0
        used += size
    return starts


def _widest_emoji(match: re.Match[str]) -> str:
    """Return a character as wide as any terminal draws one which is asked for as an emoji."""
    char = match.group()[0]
    return "\u3000" if _char_width(char) == 1 else char


def output_fits(text: str, columns: int, rows: int, *, chop: bool, may_continue_a_line: bool = False) -> bool:
    """Check rendered line heights, including wrapping and wide Unicode characters.

    Text which may begin partway along a row, after a line which earlier output left unfinished, has its first line
    given a row more to wrap onto, unless that line is empty. Whatever column it begins in, the line takes one row more
    at most than it would from the first.

    What fits is written to the terminal, which can draw an emoji made of several characters on more columns
    than they take one by one, or on fewer. It is measured by the most that any terminal draws it on.

    Measuring the text itself keeps output that needs no scrolling from paying for a
    Pager's widgets and key bindings, which would only be built to be thrown away.
    """
    plain = _styled_and_plain(text)[1]
    if may_continue_a_line and plain and not plain.startswith("\n"):
        rows -= 1
    if plain.count("\n") >= rows:
        # Every line takes a row at least, so no line needs to be measured.
        return False
    if "\ufe0f" in plain:
        plain = _AS_EMOJI_RE.sub(_widest_emoji, plain)
    lines = plain.split("\n")
    if chop:
        # Even one wide line needs a pager so its hidden columns remain
        # accessible through horizontal scrolling.
        return all(_width(line) <= columns for line in lines)
    # Count the rows a terminal wraps each line onto, which are the ones a Pager draws it on, without
    # building a control to ask on the UI thread.
    height = 0
    for line in lines:
        height += len(_row_starts(line, columns))
        if height > rows:
            return False
    return True


class _StyledText:
    """Preserve captured Rich styles while searching and scrolling plain text.

    prompt-toolkit's ANSI parser makes a fragment of every character, which for a long text
    takes seconds and hundreds of bytes for each character. So a line is parsed when it is
    asked for, which is when it is about to be shown, and no more of it than is. The parser is
    given its styles and none of its characters.
    """

    def __init__(self, styled: str) -> None:
        """Keep the text to parse lines of.

        :param styled: the text, with no escape sequences except those which set styles
        """
        self._styled = styled
        self._lines = styled.split("\n")
        # Where each line starts in the text, to find the styles still in effect there. Left
        # empty for a text with no styles.
        self._starts = array("Q")
        if "\x1b" in styled:
            self._starts = array("Q", accumulate(map(len, self._lines), lambda start, length: start + length + 1, initial=0))
        # Lines the style they start in is known for, in order, and the sequences which set it. The text starts in none.
        self._known = [0]
        self._known_styles = [""]
        # The parts of lines last asked for, the latest last, and how many bytes they take.
        self._parsed: OrderedDict[tuple[int, int, int], StyleAndTextTuples] = OrderedDict()
        self._parsed_size = 0
        self._places = lru_cache(maxsize=_MEASURED_LINES)(self._first_place)

    def fragments(self, number: int, start: int, stop: int) -> StyleAndTextTuples:
        """Return some of a line, as a fragment for each run of characters with the same style.

        :param number: the line
        :param start: the first character of it to return
        :param stop: the character after the last one to return, which is no further on than the line's end
        """
        key = number, start, stop
        fragments = self._parsed.get(key)
        if fragments is not None:
            self._parsed.move_to_end(key)
            return fragments
        self._parsed[key] = fragments = self._parse(number, start, stop)
        self._parsed_size += self._size(key, fragments)
        while self._parsed_size > _PARSED_SIZE and len(self._parsed) > 1:
            self._parsed_size -= self._size(*self._parsed.popitem(last=False))
        return fragments

    @staticmethod
    def _size(key: tuple[int, int, int], fragments: StyleAndTextTuples) -> int:
        """Return how many bytes, about, some of a line takes to keep."""
        _, start, stop = key
        return stop - start + _FRAGMENT_SIZE * (1 + len(fragments))

    def _parse(self, number: int, start: int, stop: int) -> StyleAndTextTuples:
        """Return some of a line, with its styles parsed and none of its characters.

        The parser is given one character in place of each run of them between two sequences. What it makes
        of that character is the style of the run.
        """
        line = self._lines[number]
        # How much of the line has been read, and how many of the characters read are in the text.
        read, before, styles_before = self._nearest_place(number, start)
        parsed = [styles_before]
        runs: list[str] = []
        while before < stop:
            end = line.find("\x1b", read, read + stop - before)
            sequence = None if end == -1 else _SGR_RE.match(line, end)
            if sequence is None:
                end = read + stop - before
            run = line[read + max(0, start - before) : end]
            if run:
                runs.append(run)
                parsed.append("x")
            if sequence is None:
                break
            before += end - read
            if not runs and sequence.group() in _RESETS:
                # Nothing before this has a part in the style of what is asked for.
                parsed.clear()
            parsed.append(sequence.group())
            read = sequence.end()
        return list(zip(_parsed_styles("".join(parsed)), runs, strict=True))

    def _first_place(self, number: int) -> list[tuple[int, int, str]]:
        """Return the places in a line which the style in effect there is known for, of which there is only its start."""
        return [(0, 0, self._styles_in_effect(number))]

    def _nearest_place(self, number: int, start: int) -> tuple[int, int, str]:
        """Return a place in a line from which little has to be read to find the style of one of its characters.

        A line can have a style for every few characters. So the style is kept for a place every so often, down to
        the furthest one asked about. Each is where a sequence begins, so nothing without one is gone through.

        :param number: the line
        :param start: the character
        :return: the place, how many characters of the text are before it in the line, and the sequences which set
                 the style in effect there
        """
        line = self._lines[number]
        places = self._places(number)
        while places[-1][1] <= start:
            read, before, styles = places[-1]
            # A sequence which this would be in the middle of is passed whole.
            following = line.find("\x1b", read + _STYLED_STRIDE)
            if following == -1:
                break
            before += following - read - sum(map(len, _SGR_RE.findall(line, read, following)))
            line_start = self._starts[number]
            places.append((following, before, self._styles_after(styles, line_start + read, line_start + following)))
        return places[bisect_right(places, start, key=itemgetter(1)) - 1]

    def _styles_in_effect(self, number: int) -> str:
        """Return the sequences which set the style a line starts in.

        Those are the ones since the text was last reset to no style. Rich resets after each
        piece of text it styles, so in its output nothing is in effect when a line starts.

        A text with a styled heading and nothing else is never reset after it. Reading back to the
        heading for each line shown would take as long as reading the text, every time. So the
        style is kept for a line every so often on the way, and no text is read twice but the
        little between a line and the nearest of those before it.
        """
        if not self._starts:
            return ""
        at = bisect_right(self._known, number) - 1
        line, styles = self._known[at], self._known_styles[at]
        while True:
            following = bisect_left(self._starts, self._starts[line] + _STYLE_STRIDE)
            if following >= number:
                break
            later = self._styles_after(styles, self._starts[line], self._starts[following])
            line, styles = following, later
            at += 1
            self._known.insert(at, line)
            self._known_styles.insert(at, styles)
        return self._styles_after(styles, self._starts[line], self._starts[number])

    def _styles_after(self, styles: str, start: int, stop: int) -> str:
        """Return the sequences which set the style in effect after some of the text.

        :param styles: the ones which set the style that text starts in
        :param start: where it starts
        :param stop: where it stops
        """
        since = start
        for reset in _RESETS:
            found = self._styled.rfind(reset, since, stop)
            if found != -1:
                since = found + len(reset)
        # The last of each kind, in the order they come in. Every sequence sets what it sets whatever was set before,
        # so the same one later leaves nothing of it either.
        last: dict[int | str, str] = {}
        for match in _SGR_OR_COLOR_RE.finditer(self._styled, since, stop):
            sequence = match.group()
            kind = match.lastindex or sequence
            last.pop(kind, None)
            last[kind] = sequence
        later = "".join(last.values())
        styles = later if since > start else styles + later
        return _as_one_sequence(styles) if len(styles) > _STYLE_LIMIT else styles


def _parsed_styles(text: str) -> list[str]:
    """Return the style of each character of a text, by the sequences in it.

    A part of a color can be given as more than 255. prompt-toolkit's parser writes a color with more digits than
    any has for that, and a window which is given one fails to draw. It is left out, for the color there is without.
    """
    styles = [style for style, *_ in to_formatted_text(ANSI(text))]
    return [_WRONG_COLOR_RE.sub("", style).strip() if "#" in style else style for style in styles]


def _as_one_sequence(styles: str) -> str:
    """Return one sequence which sets the style that several set together, or none if they set no style."""
    codes: list[int] = []
    for part in _parsed_styles(styles + "x")[0].split():
        color = part.removeprefix("bg:")
        named, other = (FG_ANSI_COLORS, 38) if color == part else (BG_ANSI_COLORS, 48)
        if color in named:
            codes.append(named[color])
        elif color.startswith("#"):
            codes += (other, 2, *bytes.fromhex(color[1:]))
        else:
            codes.append(_STYLE_CODES[part])
    return f"\x1b[{';'.join(map(str, codes))}m" if codes else ""


class _WrappedContent(UIContent):
    """What a window shows of a text, with each wrapped line as tall as the rows it is drawn on.

    The line at the top of the window is given from the first row to show of it, and no line has more rows
    than the window. A window scrolls inside a line only when it is taller than the window, and does that by
    going through every character above it, for every frame. It is left nothing to scroll there, so its own
    count of those rows stays at none.
    """

    def __init__(self, content: UIContent, control: "_PagerControl", width: int, height: int) -> None:
        """Take the place of the content a control made.

        :param content: what the control made
        :param control: the control, which makes the lines, measures them, and says which row is the first shown
        :param width: how many columns the window has
        :param height: how many rows it has
        """
        # Where the cursor is in the text, which the window is told in the characters it is given.
        self.source_cursor = cursor = content.cursor_position
        first_row = control.first_row
        # The line at the top of the window, if it is shown from a row after its first.
        cut = control.first_row_line
        lines = control.buffer.document.lines

        def get_line(number: int) -> StyleAndTextTuples:
            starts = control.row_starts(number, width)
            above = first_row if number == cut else 0
            under = above + height
            # The space which ends a line, as a place for the cursor after it, is one more character.
            shown = control.line(number, starts[above], starts[under] if under < len(starts) else len(lines[number]) + 1)
            if isinstance(starts, range):
                # Every character takes a column, so none is a mark on another.
                return shown
            return _draw_marks(shown, lines[number], starts[above], starts[above + 1 : under + 1])

        # The lines are got by a function which does not refer to this object, as those of _ChoppedContent are.
        super().__init__(
            get_line=get_line,
            line_count=content.line_count,
            cursor_position=Point(
                x=cursor.x - control.row_starts(cursor.y, width)[first_row if cursor.y == cut else 0], y=cursor.y
            ),
            menu_position=content.menu_position,
            show_cursor=content.show_cursor,
        )
        self._control = control
        self._height = height
        self._first_row = first_row
        self._cut = cut

    def get_height_for_line(
        self,
        lineno: int,
        width: int,
        get_line_prefix: GetLinePrefixCallable | None,  # noqa: ARG002
        slice_stop: int | None = None,  # noqa: ARG002
    ) -> int:
        """Return how many rows a line takes, or the window has if that is fewer.

        The line at the top of the window takes no rows for those above the first one shown of it.

        :param lineno: the line
        :param width: how many columns the window has
        :param get_line_prefix: not used, since a pager's window gives its lines no prefix
        :param slice_stop: not used, since a window asks for part of a line only if that is taller than it
        """
        rows = len(self._control.row_starts(lineno, width))
        if lineno == self._cut:
            rows -= self._first_row
        return min(rows, self._height)


class _ChoppedContent(UIContent):
    """What a window shows of a text whose lines are cut off at its sides: no more of a line than it has columns for.

    A window which is given whole lines reads every character of them to draw the few which fit in it.
    The ones left of it are taken off a list one at a time, each of which moves the rest of the list.
    A line of 100,000 characters scrolled to its end took a second to draw, for every frame.
    """

    def __init__(self, content: UIContent, control: "_PagerControl", width: int) -> None:
        """Take the place of the content a control made.

        :param content: what the control made
        :param control: the control, which makes the lines and says where they are cut
        :param width: how many columns the window has
        """
        # Where the cursor is in the text, which the window is told in the columns it is given.
        self.source_cursor = cursor = content.cursor_position
        first_column = control.first_column
        cut: dict[int, StyleAndTextTuples] = {}

        def get_line(number: int) -> StyleAndTextTuples:
            """Return what the window shows of a line, which it asks for more than once to draw a frame."""
            if number not in cut:
                start, empty, stop, gap = control.cut(number, first_column, width)
                if gap is not None:
                    mark = (f"class:{Cmd2Style.PAGER_LINE_CONTINUES}", _LINE_CONTINUES)
                    shown = control.line(number, start, stop) if stop > start else []
                    cut[number] = [part for part in (("", " " * empty), *shown, ("", " " * gap), mark) if part[1]]
                elif start == stop:
                    # The line ends left of the window. A window takes a click on a row it drew nothing on for
                    # one on the first character of the text, so the row is given a space, which a click on the
                    # row is then on.
                    cut[number] = [("", " ")]
                else:
                    shown = control.line(number, start, stop)
                    line = control.buffer.document.lines[number]
                    if stop <= len(line) and not control.columns(number).simple:
                        shown = _draw_marks(shown, line, start, [stop])
                    cut[number] = [("", " " * empty), *shown] if empty else shown
            return cut[number]

        start, empty, stop, _ = control.cut(cursor.y, first_column, width)
        # A window scrolls sideways to show a cursor which is past what it is given of a line. The cursor is
        # only there at the end of the text, which the pager shows no more of a line for.
        column = empty + max(0, min(cursor.x, stop - 1) - start)
        # The lines are got by a function which does not refer to this object. One which did would keep each
        # frame, and the lines it was made from, until the garbage collector next looked for such objects.
        super().__init__(
            get_line=get_line,
            line_count=content.line_count,
            cursor_position=Point(x=column, y=cursor.y),
            menu_position=content.menu_position,
            show_cursor=content.show_cursor,
        )


class _PagerControl(BufferControl):
    """Draws a pager's text.

    Wrapped lines are measured by the rows they are drawn on. Chopped ones are cut to what a window
    shows of them, which a window given the whole of them would have to do for itself.

    The styles of a line and the marks in it are added here too, and not by a lexer and processors.
    Those are given a whole line to work on, and prompt-toolkit's make a fragment of each of its characters.
    """

    def __init__(self, buffer: Buffer, styled: _StyledText, search_buffer_control: SearchBufferControl, *, chop: bool) -> None:
        """Draw a buffer as a TextArea's own control does.

        :param buffer: the text
        :param styled: the same text with its styles
        :param search_buffer_control: where what to search for is typed
        :param chop: whether lines are cut off at the sides of the window, and not wrapped
        """
        super().__init__(
            buffer=buffer,
            include_default_input_processors=False,
            search_buffer_control=search_buffer_control,
            # The match for what is typed is found here, as the search will find it once it is accepted.
            preview_search=False,
        )
        self.chop = chop
        self.styled = styled
        self._search_field = search_buffer_control
        # Where the match begins which a search last went to, or None if the last search found nothing.
        self.found: int | None = None
        # What has been typed of a search when the text was last drawn, and where the match begins which the search
        # goes to if it is accepted as it is.
        self._typed = ""
        self._previewed: int | None = None
        # How many columns of chopped lines are left of the window. The window's own count of them stays at
        # none, since it is given no more of a line than it shows.
        self.first_column = 0
        # How many rows are above the window of the first line shown, and which line that is, or None if the window shows
        # every line from its first row. The window's own count of those rows stays at none, for the same reason.
        self.first_row = 0
        self.first_row_line: int | None = None
        # The character of that line which the first row shown began with in the last frame.
        self._first_character = 0
        # How many columns the window had when it was last drawn.
        self._width = 0
        # The rows of lines, for the one width they were last asked about for.
        self._measured_width = 0
        self._measured = lru_cache(maxsize=_MEASURED_LINES)(self._measure)
        self.cut = lru_cache(maxsize=_MEASURED_LINES)(self._cut)
        self.columns = lru_cache(maxsize=_MEASURED_LINES)(self._measure_columns)
        self.matches = lru_cache(maxsize=_SEARCHED_LINES)(self._search_line)
        # The match for what is typed is looked for again for every frame, and can be a long way off.
        self.find = lru_cache(maxsize=1)(self._find)

    def row_starts(self, number: int, width: int) -> Sequence[int]:
        """Return the column each row of a line starts at in a window of a width.

        A window which is resized by dragging it has many widths, one after another, and does not need the rows
        for any but the last.
        """
        if width != self._measured_width:
            self._measured.cache_clear()
            self._measured_width = width
        return self._measured(number)

    def _measure(self, number: int) -> Sequence[int]:
        """Return the column each row of a line starts at, for the width they were last asked about for."""
        # The space is the one prompt-toolkit ends each line of a buffer with, as a place for the cursor after it.
        return _row_starts(self.buffer.document.lines[number] + " ", self._measured_width)

    def _measure_columns(self, number: int) -> _Columns:
        """Return where the characters of a line are by the columns they are drawn on."""
        return _Columns(self.buffer.document.lines[number])

    def _cut(self, number: int, first_column: int, width: int) -> tuple[int, int, int, int | None]:
        """Return what a window shows of a chopped line.

        A character two columns wide which is half left or half right of the window is not drawn, and the
        column for its other half is left empty. A window given the whole line draws one which is half right
        of it. Terminals cannot: some draw it over the character before it, and others leave what was there.

        The last column of a line which goes on right of the window is for the mark which says so. A window
        one column wide has no room for both the mark and some of the line, and shows the line.

        :param number: the line
        :param first_column: how many columns of it are left of the window
        :param width: how many columns the window has
        :return: the first character shown, how many empty columns are before it, the character after the
                 last one shown, and how many empty columns are between that one and the mark, or None if the
                 line does not go on. The space which ends a line, as a place for the cursor after it, counts
                 as a character of it.
        """
        line = self.buffer.document.lines[number]
        columns = self.columns(number)
        start = columns.at(first_column)
        before = columns.before(start)
        if before < first_column:
            # The line ends left of the window, and so does the space which ends it.
            return start, 0, start, None
        empty = before - first_column
        room = width - empty
        markable = width > 1 and room > 0
        if columns.simple:
            if markable and start + room < len(line):
                return start, empty, start + room - 1, 0
            return start, empty, min(start + room, len(line) + 1), None
        stop = start
        # Where to stop, and how many columns that leaves empty, if the last column is for the mark.
        stop_before_mark, gap = start, room - 1
        # The accents on the last character shown take no columns, and are shown with it.
        while stop < len(line) and (size := _char_width(line[stop])) <= room:
            room -= size
            stop += 1
            if room > 0:
                stop_before_mark, gap = stop, room - 1
        if markable and stop < len(line):
            return start, empty, stop_before_mark, gap
        return start, empty, stop + 1 if stop == len(line) and room > 0 else stop, None

    def create_content(self, width: int, height: int, preview_search: bool = False) -> UIContent:
        """Return what to show, as BufferControl makes it but for how tall wrapped lines are and how much of chopped ones."""
        content = super().create_content(width, height, preview_search)
        document = self.buffer.document
        # How much there is to show of what is at the cursor: a match which a search went to, for as long as nothing
        # else has moved the cursor. A click or a key which scrolls can put it where a match starts too, and neither
        # is to show more of the line for that.
        length = len(self.search_state.text) if self.found == self.buffer.cursor_position else 0
        self._typed, self._previewed = "", None
        if get_app().layout.search_target_buffer_control is self:
            self._typed = self._search_field.buffer.text
        if self._typed:
            backward = self.search_state.direction == SearchDirection.BACKWARD
            self._previewed = self.find(self._typed, self.buffer.cursor_position, backward=backward, at=True)
        if self._previewed is not None:
            # The match for what is typed is shown as if the cursor were at it, wherever the cursor is.
            row, column = document.translate_index_to_position(self._previewed)
            content.cursor_position = Point(x=column, y=row)
            length = len(self._typed)
        cursor = content.cursor_position
        if not self.chop:
            if self.first_row_line is not None:
                starts = self.row_starts(self.first_row_line, width)
                if width != self._width:
                    # The rows of a line are other ones in a window of another width. The one to show the line
                    # from is the one with the character which was the first shown.
                    self.first_row = bisect_right(starts, self._first_character) - 1
                # A search which is given up puts back a row which was counted for the width the window then had.
                self.first_row = min(self.first_row, len(starts) - 1)
            self.first_row = self._scroll_rows(cursor, length, width, height)
            if self.first_row_line is not None:
                self._first_character = self.row_starts(self.first_row_line, width)[self.first_row]
            self._width = width
            return _WrappedContent(content, self, width, height)
        lines = document.lines
        if (cursor.y, cursor.x) != (len(lines) - 1, len(lines[-1])):
            # As a window does, scroll sideways no further than shows the cursor, wherever a search put it. That
            # is at the start of a match, which is shown to its end if the window has room for it. The end of the
            # text is where a jump to it puts the cursor, to look for a match from, and is the end of nothing
            # which the reader asked to see more of.
            columns = self.columns(cursor.y)
            before, end = columns.before(cursor.x), columns.before(cursor.x + length)
            if length and width > 1 and cursor.x + length < len(lines[cursor.y]):
                # The line goes on after the match, so the last column is for the mark which says so.
                end += 1
            self.first_column = max(min(self.first_column, before), before + 1 - max(1, width), min(before, end - width))
        self._width = width
        return _ChoppedContent(content, self, width)

    def _scroll_rows(self, cursor: Point, length: int, width: int, height: int) -> int:
        """Return the first row to show of the line at the top of the window, and note in first_row_line which that is.

        A line taller than the window is the only one shown, with the cursor on it, and is scrolled as a window does:
        no further than shows the cursor, and leaving no empty rows under the line. A key which scrolls can put any other
        line at the top of the window from a row after its first. It stays there for as long as the line the cursor is
        on is in the window whole, which is as far as a window scrolls to show it, and is shown from its first row once
        the window scrolls. Its rows from the cursor's on are shown either way.

        A window which has become taller or wider can have more room than there is text from the line at its top
        on. It fills that with the lines above, and would show that line under them with the rows above its first
        one shown missing. So the text is then shown from as far down as last_top() says it goes, which is also
        where a jump to the end of the text shows it from, and leaves no rows to spare under the text.

        The place after the end of a line is no character. It can be on a row of its own, which is not scrolled
        to: the row before that is what there is to show. A match at the cursor can end on a row further down,
        and is shown to its end for as long as that leaves the row it begins on in the window.

        :param cursor: where the cursor is shown
        :param length: how many characters there are to show of the match there, or 0 if it is at none
        :param width: how many columns the window has
        :param height: how many rows it has
        """
        starts = self.row_starts(cursor.y, width)
        if cursor.x >= len(self.buffer.document.lines[cursor.y]):
            row = bisect_left(starts, cursor.x) - 1
        else:
            row = bisect_right(starts, cursor.x) - 1
        top = self.first_row_line
        if len(starts) <= height:
            lines = self.buffer.document.lines
            if (cursor.y, cursor.x) == (len(lines) - 1, len(lines[-1])):
                # A jump to the end of the text put the cursor there.
                self.first_row_line, first = self.last_top(width, height)
                return first
            if top is None or top > cursor.y:
                self.first_row_line = None
                return 0
            first = max(0, min(self.first_row, row)) if top == cursor.y else self.first_row
            rows = -first
            for number in range(top, cursor.y + 1):
                rows += len(self.row_starts(number, width))
                if rows > height:
                    self.first_row_line = None
                    return 0
            # A line has a row at least, so the end of the text is further down than the window reaches with
            # more lines than it has rows from its top on, and those lines need not be measured to know that.
            if len(lines) - top <= height and (top, first) > (end := self.last_top(width, height)):
                self.first_row_line, first = end
            return first
        self.first_row_line = cursor.y
        last = bisect_right(starts, cursor.x + length - 1) - 1 if length else row
        return max(min(self.first_row, row, len(starts) - height), row + 1 - height, min(row, last + 1 - height), 0)

    def show_from(self, line: int, row: int, width: int) -> None:
        """Show a line at the top of the window from one of its rows, as a key which scrolls asks.

        :param line: the line
        :param row: the first row of it to show
        :param width: how many columns the window has, which the row was counted for
        """
        self.first_row_line, self.first_row = line, row
        self._first_character = self.row_starts(line, width)[row]

    def last_top(self, width: int, height: int) -> tuple[int, int]:
        """Return the line and the row of it at the top of the window when the end of the text is at its bottom.

        Nothing is shown after a line taller than the window. So the line after the last of those is as far as the
        window goes if the lines after it do not fill it, and so is the first line if the whole text does not.
        A line which fills its last row has one more for the space which ends it. Nothing would be seen of the
        line with that row at the top of the window, so the line after it is at the top instead. That row is the
        last one of a line taller than the window all the same, which is scrolled to its end.

        :param width: how many columns the window has
        :param height: how many rows it has
        """
        lines = self.buffer.document.lines
        left, number = height, len(lines) - 1
        while number > 0 and (rows := len(self.row_starts(number, width))) < left:
            left -= rows
            number -= 1
        starts = self.row_starts(number, width)
        last = len(lines) - 1
        if len(starts) > height:
            return (number + 1, 0) if number < last else (number, len(starts) - height)
        row = max(0, len(starts) - left)
        if row and number < last and row == len(starts) - 1 and starts[row] == len(lines[number]):
            return number + 1, 0
        return number, row

    def preferred_height(
        self,
        width: int,
        max_available_height: int,
        wrap_lines: bool,
        get_line_prefix: GetLinePrefixCallable | None,  # noqa: ARG002
    ) -> int | None:
        """Return how many rows the text takes, as BufferControl does, but without making a frame to measure.

        Making one scrolls the text for the window it is made for, and this one would have a single row.
        """
        count = self.buffer.document.line_count
        if not wrap_lines:
            return count
        height = 0
        for number in range(min(count, max_available_height)):
            height += len(self.row_starts(number, width))
            if height >= max_available_height:
                return max_available_height
        return height

    def line(self, number: int, start: int, stop: int) -> StyleAndTextTuples:
        """Return some of a line as it is shown, with its styles and with its matches and what is selected marked.

        :param number: the line
        :param start: the first character of it to return
        :param stop: the character after the last one to return. The space which ends a line, as a place for the
                     cursor after it, counts as a character of it.
        """
        document = self.buffer.document
        length = len(document.lines[number])
        fragments = self.styled.fragments(number, start, min(stop, length))
        if stop > length:
            fragments = [*fragments, ("", " ")]
        line_start = document.translate_row_col_to_index(number, 0)
        for text, gone_to, name, current in (
            # Every match is marked, and the one which was last gone to apart from the others. The cursor does not
            # say which that is: it is hidden, and goes with the text as it is scrolled.
            (self.search_state.text, self.found, "search", Cmd2Style.PAGER_SEARCH_CURRENT),
            (self._typed, self._previewed, "incsearch", "incsearch.current"),
        ):
            if text:
                fragments = _mark(
                    fragments,
                    (
                        (
                            match - start,
                            match + len(text) - start,
                            f" class:{name} " + (f"class:{current} " if line_start + match == gone_to else ""),
                        )
                        for match in self.matches(text, number).between(start, stop)
                    ),
                )
        selected = document.selection_range_at_line(number)
        if selected is not None:
            # A line with nothing in it is shown as selected by the space which ends it.
            first, last = selected if length else (0, 1)
            fragments = _mark(fragments, [(first - start, last - start, " class:selected ")])
        return fragments

    def _pattern(self, text: str, *, runs: bool = False) -> re.Pattern[str]:
        """Return what finds a text as prompt-toolkit's search does, which leaves case out of it if it is told to.

        :param text: what to look for
        :param runs: whether to find as many matches at once as there are with nothing between them
        """
        found = re.escape(text)
        if runs:
            # The first is looked for by itself, since it takes far longer to look for what begins with a group. None
            # of the others is ever given back, since nothing has to follow them.
            found += f"(?:{found})*+"
        return re.compile(found, re.IGNORECASE if self.search_state.ignore_case() else re.NOFLAG)

    def _search_line(self, text: str, number: int) -> _Matches:
        """Return where the matches of a text are in a line."""
        # A match can only begin inside another if what the text begins with is in it again.
        overlaps = self._pattern(text[0]).search(text, 1) is not None
        runs = self._pattern(text, runs=True) if overlaps else None
        return _Matches(self._pattern(text), len(text), self.buffer.document.lines[number], runs)

    def _find(self, text: str, position: int, *, backward: bool, at: bool = False) -> int | None:
        """Return where the match after a place in the buffer begins, or the one before it, or None if there is none.

        The matches are the ones which are marked: in each line, the first one, and then the first after the
        end of each. The text can be found again inside one of those, as "aa" is one character on in "aaa".
        prompt-toolkit's search goes to such a match forwards and not backwards, and from the end of a line
        backwards it finds the last "aa" of "aaa", which is not the one marked.

        A search which reaches the end of the buffer goes on from its start, and the other way around.

        :param text: what to look for
        :param position: where to look from. Forwards, no match which begins there or before is found
                         without going around. Backwards, none which ends after there is.
        :param backward: whether to look for the match before, and not the one after
        :param at: whether a match which begins where the search looks from is found forwards
        """
        pattern = self._pattern(text)
        document = self.buffer.document
        whole, lines = document.text, document.lines

        def last_marked(number: int, stop: int) -> int | None:
            """Return where the last match begins which ends no further on in a line than a column."""
            last = self.matches(text, number).last_before(stop)
            return None if last is None else document.translate_row_col_to_index(number, last)

        row, column = document.translate_index_to_position(position)
        line_start = position - column
        if backward:
            found = last_marked(row, column)
            if found is not None:
                return found
            # In a line before this one, or else the last one there is.
            for limit in (line_start, len(whole)):
                offset = Document(whole, limit).find_backwards(text, ignore_case=self.search_state.ignore_case())
                if offset is not None:
                    row = document.translate_index_to_position(limit + offset)[0]
                    return last_marked(row, len(lines[row]))
            return None
        for match in self.matches(text, row).between(column, len(lines[row])):
            if match > column - at:
                return line_start + match
        # In a line after this one, or else the first one there is. It is the first one in its line either way.
        first = pattern.search(whole, line_start + len(lines[row])) or pattern.search(whole)
        return None if first is None else first.start()

    def mouse_handler(self, mouse_event: MouseEvent) -> "NotImplementedOrNone":
        """Handle a click, which a window reports by the character it was on of the line it was given."""
        position = mouse_event.position
        column = position.x
        if self.chop:
            start, empty, stop, gap = self.cut(position.y, self.first_column, self._width)
            if start == stop or (gap is not None and position.x >= empty + stop - start):
                # The line ends left of the window, or the click is on the mark which says that it goes on, so
                # the click is on no character of it. The cursor would go to one which is not shown, and the
                # window would scroll sideways to show it there.
                return None
            column = start + max(0, position.x - empty)
        elif position.y == self.first_row_line:
            column += self._first_character
        return super().mouse_handler(
            MouseEvent(Point(x=column, y=position.y), mouse_event.event_type, mouse_event.button, mouse_event.modifiers)
        )


class _SearchField(Buffer):
    """What is typed to search for, which is one line.

    A match is in one line, and is marked line by line. What is pasted, or cut from a prompt, can be several
    lines. prompt-toolkit looks for those as they are, so only the first of them is put in the field.
    """

    def insert_text(self, data: str, overwrite: bool = False, move_cursor: bool = True, fire_event: bool = True) -> None:
        """Insert the first line of what is typed or pasted."""
        super().insert_text(data.partition("\n")[0], overwrite, move_cursor, fire_event)

    def paste_clipboard_data(self, data: ClipboardData, paste_mode: PasteMode = PasteMode.EMACS, count: int = 1) -> None:
        """Insert the first line of what was cut, where the cursor is, however it was selected."""
        super().paste_clipboard_data(ClipboardData(data.text.partition("\n")[0]), paste_mode, count)


class Pager:
    """Scrollable, searchable output; the host supplies the persistent toolbar."""

    def __init__(self, text: str, *, chop: bool) -> None:
        """Build an independent view without creating an application or input reader."""
        self.closed = threading.Event()
        self.on_close: Callable[[], None] = self.closed.set
        self.chop = chop
        styled, plain = _styled_and_plain(text)
        self.search = SearchToolbar(_SearchField())
        self.text = TextArea(
            text=plain,
            read_only=True,
            wrap_lines=not chop,
            search_field=self.search,
            # A text which is submitted is emptied, as a prompt's is, unless whatever takes it says to keep it.
            accept_handler=lambda _buffer: True,
        )
        # A TextArea makes its own control, which takes a wrapped line for as tall as prompt-toolkit does
        # and gives a window the whole of a chopped one.
        self._control = _PagerControl(self.text.buffer, _StyledText(styled), self.search.control, chop=chop)
        self.text.control = self.text.window.content = self._control
        self.text.window.always_hide_cursor = to_filter(True)
        # The frame after which a key which scrolls last set the window's offsets, and where it put the cursor.
        self._placed: tuple[WindowRenderInfo, int] | None = None
        # Whether a jump or a search has put the cursor where it is since a key which scrolls last did. Where
        # the cursor is does not say: a match which begins the first line shown is where scrolling left it.
        self._jumped = False
        # Where a jump or a search left the cursor, once a key which scrolls has moved it from there.
        self._origin: int | None = None
        # Which way the last search to be accepted went. prompt-toolkit's own note of that is changed by starting one.
        self._direction = SearchDirection.FORWARD
        # The window's offsets when a search was begun, and how far sideways chopped lines were scrolled.
        self._before_search: tuple[int, int, int | None, int] = (0, 0, None, 0)
        self.container = HSplit(
            [
                self.text,
                self.search,
                ConditionalContainer(
                    Window(
                        FormattedTextControl(" Space/PgDn: next  b/PgUp: back  /: search  n: next match  q: quit"),
                        height=1,
                        style="class:bottom-toolbar",
                    ),
                    filter=~is_searching,
                ),
            ]
        )
        self.bindings = bindings = KeyBindings()
        focused = has_focus(self.text)

        @bindings.add("<any>", filter=focused)
        def ignore(event: KeyPressEvent) -> None:
            # Pager keystrokes must not become commands at the next prompt.
            pass

        @bindings.add("q", filter=focused)
        @bindings.add("c-c", filter=focused)
        def close(event: KeyPressEvent) -> None:  # noqa: ARG001
            self.on_close()

        def begun_by_escape(event: KeyPressEvent) -> tuple[list[KeyPress], bool]:
            """Return the keys which an Escape began, and whether it was pressed for itself."""
            queue = event.key_processor.input_queue
            typed = [press for press in queue if press.key not in _NOT_TYPED]
            if all(press.data == "\x1b" for press in typed):
                # prompt-toolkit holds the last of several Escapes for half a second, to see if it begins another key.
                # The pager is closed by then, and it would come to the next prompt, alone or with the next key typed.
                while held := event.app.input.flush_keys():
                    queue.extend(held)
                    typed.extend(held)
            count, pressed = _keys_begun_by_escape(event.key_sequence[-1].data, typed)
            return typed[:count], pressed

        def drop(event: KeyPressEvent, presses: list[KeyPress]) -> None:
            for press in presses:
                event.key_processor.input_queue.remove(press)

        @bindings.add("escape", filter=focused, eager=True)
        def escape(event: KeyPressEvent) -> None:
            # A terminal sends Escape for the key itself. It also sends it before a key which is pressed with
            # Alt, and to begin a key which prompt-toolkit has no name for. The pager has no use for such a
            # key, and closed by its Escape would leave the rest of it for the next prompt. A key which
            # arrived after that is one of its own, and is handled as it would be had it arrived later.
            begun, pressed = begun_by_escape(event)
            drop(event, begun)
            if pressed:
                self.on_close()

        for keys, pages in (
            ((" ", "pagedown", "f", "c-f"), 1.0),
            (("b", "pageup", "c-b"), -1.0),
            (("d", "c-d"), 0.5),
            (("u", "c-u"), -0.5),
        ):
            for key in keys:
                bindings.add(key, filter=focused)(partial(self._scroll_page, pages=pages))

        @bindings.add("j", filter=focused)
        @bindings.add("down", filter=focused)
        @bindings.add("enter", filter=focused)
        @bindings.add("c-j", filter=focused)  # Enter, from a terminal which sends a line feed for it.
        def down(event: KeyPressEvent) -> None:
            self._scroll(event, 1)

        @bindings.add("k", filter=focused)
        @bindings.add("up", filter=focused)
        def up(event: KeyPressEvent) -> None:
            self._scroll(event, -1)

        @bindings.add("right", filter=focused)
        @bindings.add("l", filter=focused)
        def right(event: KeyPressEvent) -> None:
            self._scroll_horizontal(event, 1)

        @bindings.add("left", filter=focused)
        @bindings.add("h", filter=focused)
        def left(event: KeyPressEvent) -> None:
            self._scroll_horizontal(event, -1)

        @bindings.add("g", filter=focused)
        @bindings.add("home", filter=focused)
        def first(event: KeyPressEvent) -> None:
            self._jumped = True
            event.current_buffer.cursor_position = 0

        @bindings.add("G", filter=focused)
        @bindings.add("end", filter=focused)
        def last(event: KeyPressEvent) -> None:
            self._jumped = True
            buffer = event.current_buffer
            buffer.cursor_position = len(buffer.text)
            info = self.text.window.render_info
            if self.chop and info is not None:
                # Chopped lines stay where they are scrolled to sideways, if any line of the last screen reaches
                # that far. The end of the widest of them is as far as there is anything to scroll to.
                lines = buffer.document.lines
                shown = range(max(0, len(lines) - info.window_height), len(lines))
                reach = max(self._control.columns(number).before(len(lines[number])) for number in shown)
                self._control.first_column = min(self._control.first_column, reach)

        @bindings.add("/", filter=focused)
        def find(event: KeyPressEvent) -> None:  # noqa: ARG001
            self._start_search(SearchDirection.FORWARD)

        @bindings.add("?", filter=focused)
        def find_backwards(event: KeyPressEvent) -> None:  # noqa: ARG001
            self._start_search(SearchDirection.BACKWARD)

        @bindings.add("n", filter=focused)
        def next_match(event: KeyPressEvent) -> None:
            self._search_again(event.current_buffer, reverse=False)

        @bindings.add("N", filter=focused)
        def previous_match(event: KeyPressEvent) -> None:
            self._search_again(event.current_buffer, reverse=True)

        # prompt-toolkit's own bindings stay in effect whatever bindings an application is given, and one
        # of them for a key is preferred to the binding for any key above. For a text they move its cursor,
        # select some of it, submit it, start a search of their own and clear the screen. So every other
        # key is ignored by name, and at once, since some of them begin a sequence of keys which
        # prompt-toolkit has a binding for.
        used = {binding.keys for binding in bindings.bindings}
        for key in Keys:
            if key not in _NOT_TYPED and (key,) not in used:
                bindings.add(key, filter=focused, eager=True)(ignore)

        # Explicit search bindings also work when the main prompt uses Vi mode.
        @bindings.add("enter", filter=is_searching)
        def accept(event: KeyPressEvent) -> None:  # noqa: ARG001
            # A search becomes the one which the next match is looked for by once it is accepted, and no
            # sooner. One which is given up, by whichever key, then leaves the last one as it was.
            searched = self._control.search_state
            field = self.search.control.buffer
            self._direction = searched.direction
            self._jumped = True
            if field.text:
                # With nothing typed, what was looked for last is looked for again.
                searched.text = field.text
            field.append_to_history()
            stop_search()
            # The match is one of those which are marked, as the next one and the one before will be. Forwards,
            # it can be the one the cursor is at.
            buffer = self.text.buffer
            backward = searched.direction == SearchDirection.BACKWARD
            found = None
            if searched.text:
                found = self._control.find(searched.text, buffer.cursor_position, backward=backward, at=True)
            if found is None or found == buffer.cursor_position:
                # Nothing was found, or the match which the cursor is at. Something else can have been, and
                # been shown, before all of what to look for was typed.
                self._show_as_before_search()
            if found is not None:
                buffer.cursor_position = found
            self._control.found = found

        @bindings.add("escape", filter=is_searching, eager=True)
        def escape_search(event: KeyPressEvent) -> None:
            # As for the text, only the key itself gives the search up, and not one which begins another key. That
            # one is no part of what to look for, nor is what it begins a key for the text. A second Escape is left
            # for the text, which then has the focus.
            begun, pressed = begun_by_escape(event)
            if pressed:
                give_up(event)
            else:
                drop(event, begun)

        @bindings.add("c-c", filter=is_searching)
        @bindings.add("c-g", filter=is_searching)
        def give_up(event: KeyPressEvent) -> None:  # noqa: ARG001
            stop_search()
            self._show_as_before_search()

        # While a search is typed, prompt-toolkit goes to the next match with these keys, or to the one before.
        # That moves the cursor and says which way the search goes, and neither is undone by giving the search up.
        # Ctrl-L clears the screen, for which prompt-toolkit first goes back to the one which is to be as it was once
        # the pager is closed. Ctrl-O submits what is typed as a prompt's line. Ctrl-Q inserts the key after it as a
        # character, whatever the key is for. The application goes on waiting for that key once the search is left,
        # and would take the pager's next one for it, or the next prompt's.
        for key in ("up", "down", "c-r", "c-s", "c-l", "c-o", "c-q"):
            bindings.add(key, filter=is_searching)(ignore)

    def _start_search(self, direction: SearchDirection) -> None:
        """Begin a search, and note what the window shows, which the search can scroll before it finds nothing."""
        control, window = self._control, self.text.window
        self._before_search = (window.vertical_scroll, control.first_row, control.first_row_line, control.first_column)
        start_search(direction=direction)

    def _show_as_before_search(self) -> None:
        """Show what the window showed when the last search was begun.

        A match is shown while a search is typed, wherever the cursor is, and the window scrolls to it. The
        cursor has not moved when a search is given up or finds nothing. The window scrolls no further than
        shows the cursor, and so would stay wherever the last match shown left it.
        """
        control = self._control
        self.text.window.vertical_scroll, control.first_row, control.first_row_line, control.first_column = self._before_search

    def _search_again(self, buffer: Buffer, *, reverse: bool) -> None:
        """Go to the next match, counted from the last one for as long as that is shown.

        A search starts where the cursor is, and that is the last match until a key which scrolls
        moves the cursor to keep it in the window. A reader who scrolls a few rows to read around
        a match has not left it. One who has scrolled it out of the window is looking elsewhere,
        and the next match is then the first one past the edge of the window it left by.

        :param buffer: the pager's text
        :param reverse: whether to look the other way from the one the last search went
        """
        searched = self._control.search_state
        if not searched.text:
            # Nothing has been searched for. A search for no text finds it wherever it starts, and wraps around.
            return
        backward = (self._direction == SearchDirection.BACKWARD) != reverse
        position, at = self._search_start(buffer, backward=backward)
        found = self._control.find(searched.text, position, backward=backward, at=at)
        if found is not None:
            # The only match there is can be where the search started from, which is not where the cursor is
            # once a key which scrolls has moved it.
            buffer.cursor_position = found
            self._jumped = True
            self._control.found = found

    def _search_start(self, buffer: Buffer, *, backward: bool) -> tuple[int, bool]:
        """Return where the next match is looked for from, and whether one which begins right there is the next.

        One which begins at the last match is that match. One which begins at an edge of what is shown has
        not been gone to, and is the next one forwards. Backwards, it is one which can end at the edge.

        :param buffer: the pager's text
        :param backward: whether the match before is looked for, and not the one after
        """
        info = self.text.window.render_info
        if (
            info is None
            or self._origin is None
            or self._placed is None
            # A jump or a search has moved the cursor since it was scrolled, as has a click if it is elsewhere.
            or self._jumped
            or self._placed[1] != buffer.cursor_position
        ):
            return buffer.cursor_position, False
        document = buffer.document
        begin, end = self._shown(info)
        if self._origin < begin:
            return begin, not backward
        if self._origin >= end:
            return end, not backward
        if self.chop:
            # The line is shown, which is not to say that all of it is.
            line, column = document.translate_index_to_position(self._origin)
            edge = self._side_passed(info, line, column)
            if edge is not None:
                return document.translate_row_col_to_index(line, edge), not backward
        return self._origin, False

    def _shown(self, info: WindowRenderInfo) -> tuple[int, int]:
        """Return where in the text what the window shows begins, and where what is under the window begins.

        Chopped lines take a row each. Wrapped ones are shown a row at a time: the window starts on any row of
        a line taller than it is, and it shows as many rows of its last line as it has left.

        :param info: the last frame drawn
        """
        window = self.text.window
        document = self.text.document
        number = window.vertical_scroll
        if self.chop:
            under = number + info.window_height
            end = document.translate_row_col_to_index(under, 0) if under < document.line_count else len(document.text) + 1
            return document.translate_row_col_to_index(number, 0), end
        starts = self._control.row_starts(number, info.window_width)
        # Only the first line shown can have rows above the window, and only a line taller than it has.
        above = min(self._control.first_row, len(starts) - 1)
        begin = document.translate_row_col_to_index(number, starts[above])
        rows = info.window_height
        while above + rows >= len(starts):
            # The window shows the line to its end.
            rows -= len(starts) - above
            number += 1
            if number == document.line_count:
                return begin, len(document.text) + 1
            starts, above = self._control.row_starts(number, info.window_width), 0
        return begin, document.translate_row_col_to_index(number, starts[above + rows])

    def _side_passed(self, info: WindowRenderInfo, number: int, column: int) -> int | None:
        """Return the side of the window which a column of a chopped line is beyond, or None if the column is shown.

        Chopped lines are scrolled sideways, so some of a line is shown without the rest.

        :param info: the last frame drawn
        :param number: a line the window shows
        :param column: a column of that line
        :return: the first column shown, if the column is before it; the one after the last column shown, if
                 the column is that one or after it
        """
        start, _, stop, _ = self._control.cut(number, self._control.first_column, info.window_width)
        if start <= column < stop:
            return None
        return start if column < start else stop

    def _scroll_page(self, event: KeyPressEvent, *, pages: float) -> None:
        info = self.text.window.render_info
        if info is not None:
            amount = max(1, int(max(1, info.window_height - 1) * abs(pages)))
            self._scroll(event, amount if pages > 0 else -amount)

    def _scroll(self, event: KeyPressEvent, rows: int) -> None:
        """Move what is shown by display rows, including within a wrapped line.

        The rows are counted from the first one shown, wherever the cursor is. It is hidden, and
        is at the bottom of the window after a jump to the end of the text or to a match below
        what was shown, since the window scrolls no further than it must to show it.
        """
        window = self.text.window
        info = window.render_info
        if info is None or info.window_width == 0:
            return
        buffer = event.current_buffer
        document = buffer.document

        def height(number: int) -> int:
            return 1 if self.chop else len(self._control.row_starts(number, info.window_width))

        def is_tall(number: int) -> bool:
            return height(number) > info.window_height

        def last_row(number: int) -> int:
            """Return the last row of a line which scrolling can stop at.

            A line taller than the window is the only one shown, down to the row which puts its end
            at the bottom of the window. A line which fills its last row has one more for the space
            which ends it. Nothing would be seen of the line with that one at the top of the window,
            and a window shows no row for a cursor which is after the end of a line.
            """
            last = height(number) - info.window_height if is_tall(number) else height(number) - 1
            if self.chop or last == 0:
                return last
            starts = self._control.row_starts(number, info.window_width)
            return last - 1 if starts[last] == len(document.lines[number]) else last

        shown = self._window_shows_cursor(buffer, info)
        self._leave(buffer)
        line = start = window.vertical_scroll if shown else document.cursor_position_row
        if shown:
            # Only the line at the top of the window can be shown from a row after its first.
            row = self._control.first_row if line == self._control.first_row_line else 0
        elif self.chop:
            row = 0
        elif buffer.cursor_position == len(document.text):
            # No frame has shown where a jump to the end of the text takes the window, which is as far as it goes.
            start, row = self._control.last_top(info.window_width, info.window_height)
            line = start
        else:
            # No frame has shown where a jump or a search put the cursor, so the rows are counted from the one it is on.
            row = bisect_right(self._control.row_starts(line, info.window_width), document.cursor_position_col) - 1
        row = min(row, last_row(line))

        target = row + rows
        if rows < 0 and row > 0 and is_tall(line):
            # Nothing is shown with a line taller than the window. So the rows of it above the window
            # come before anything above the line, however many rows the line above has to count on.
            target = max(0, target)
        while target < 0 and line > 0:
            line -= 1
            target += height(line)
        if line < start and not is_tall(line):
            # Scrolling back has ended on the row a line has for the space which ends it, which is never the first
            # one shown. The row before is, and not the line after, which a row back would never get past.
            target = min(target, last_row(line))
        if line < start and target > 0 and is_tall(line) and (line < start - 1 or row > 0):
            # Scrolling back has ended inside a line taller than the window, with other lines or rows between it
            # and what was shown. The window shows that line without anything after it, so the rows just before
            # the ones it showed until now would be passed. The line after is no further back than was asked for.
            line, target = line + 1, 0
        while target > last_row(line) and line < document.line_count - 1:
            if is_tall(line):
                # Nothing after a line taller than the window is shown with it. So what follows
                # it is new to the reader once the end of the line has been shown, and no sooner.
                if line == start and row == last_row(line):
                    line, target = line + 1, 0
                else:
                    target = last_row(line)
                break
            target -= height(line)
            line += 1
        target = max(0, min(target, last_row(line)))
        if self.chop:
            self._show_chopped(buffer, info, line, self._control.first_column)
            return
        past_end = False
        # A line has a row at least. So with more lines from the first one shown on than the window has rows, the
        # end of the text is further down than the window reaches, and the last lines need not be measured for it.
        if document.line_count - line <= info.window_height:
            end = self._control.last_top(info.window_width, info.window_height)
            if end < (line, target) and ((start, row) <= end or (line, target) < (start, row)):
                # Scrolling stops with the end of the text at the bottom of the window, and goes no further from
                # there. A search can leave the window further down, with whole lines in it and rows to spare under
                # the last of them. Scrolling back from there fills those rows before it goes further back.
                line, target = end
            past_end = end < (line, target)
        # The cursor is put where the first row shown begins, which is where a search then starts. A window shows
        # a line taller than it is from the row its cursor is on, or from further up.
        column = self._control.row_starts(line, info.window_width)[target]
        buffer.cursor_position = document.translate_row_col_to_index(line, column)
        window.vertical_scroll = line
        if past_end:
            # Only a search leaves the window further down than the end of the text at its bottom. It shows whole
            # lines then, and scrolling on from there changes nothing: a window moves the line it is told to start
            # with no further down than shows the end of the text. Where that is, is the window's to say.
            self._control.first_row_line, self._control.first_row = None, 0
        else:
            self._control.show_from(line, target, info.window_width)
        self._placed = (info, buffer.cursor_position)
        self._jumped = False

    def _scroll_horizontal(self, event: KeyPressEvent, direction: int) -> None:
        window = self.text.window
        info = window.render_info
        if info is None or not self.chop:
            return
        buffer = event.current_buffer
        shown = self._window_shows_cursor(buffer, info)
        self._leave(buffer)
        top = window.vertical_scroll if shown else buffer.document.cursor_position_row
        offset = max(0, self._control.first_column + direction * max(1, info.window_width // 2))
        self._show_chopped(buffer, info, top, offset)

    def _leave(self, buffer: Buffer) -> None:
        """Note where the cursor is before scrolling moves it, if a jump or a search put it there."""
        if self._jumped or self._placed is None or self._placed[1] != buffer.cursor_position:
            self._origin = buffer.cursor_position

    def _window_shows_cursor(self, buffer: Buffer, info: WindowRenderInfo) -> bool:
        """Return whether the window's offsets are the ones the text is shown at with the cursor where it is.

        They are once a frame has been drawn with the cursor there, and when a key which scrolls has set
        them for it since the last frame. They are not after a jump or a search has moved the cursor and
        before the frame which shows where that took the text. All the keys which arrive together are
        handled before that frame, and one of them which scrolls then has only the cursor to go by.

        :param buffer: the pager's text
        :param info: the last frame drawn
        """
        if self._placed == (info, buffer.cursor_position):
            return True
        # A search which is still being typed is drawn with the cursor at its match, which is not where the cursor is.
        content = info.ui_content
        drawn = content.source_cursor if isinstance(content, (_WrappedContent, _ChoppedContent)) else content.cursor_position
        return (drawn.y, drawn.x) == (buffer.document.cursor_position_row, buffer.document.cursor_position_col)

    def _show_chopped(self, buffer: Buffer, info: WindowRenderInfo, top: int, offset: int) -> None:
        """Show chopped lines from a line down, and from a column of them on.

        The text is shown from no further sideways than keeps the cursor in the window, and the
        cursor can be no further right than its line ends. Chopped lines never wrap, so every row
        of the window is a line, and the cursor is hidden. So it goes to the first line shown which
        reaches the column, whichever row that is on. A title or a blank line then holds back
        neither the rows under it nor the ones which scroll past it. Where no line shown reaches
        the column, the end of the widest of them is as far as there is anything to scroll to.

        The column asked for can be the second one of a character two columns wide. The cursor
        is then put after that character, which is as near as it can be, and the text is shown
        from the column asked for all the same. Shown from where the cursor is, it would move
        sideways by a column for each such line which came to be the one the cursor is on.

        :param buffer: the pager's text
        :param info: the last frame drawn
        :param top: the first line to show
        :param offset: how many columns to scroll past
        """
        lines = buffer.document.lines
        # A window shows no less than a screen of the text. So a line which is asked to be scrolled past can
        # stay on the screen, and counts among the lines which do or do not reach the column.
        top = max(0, min(top, len(lines) - info.window_height))
        widest, reach = top, -1
        for number in range(top, min(top + info.window_height, len(lines))):
            width = self._control.columns(number).before(len(lines[number]))
            if width > reach:
                widest, reach = number, width
                if width >= offset:
                    break
        column = self._control.columns(widest).at(offset)
        buffer.cursor_position = buffer.document.translate_row_col_to_index(widest, column)
        self.text.window.vertical_scroll = top
        self._control.first_column = min(offset, reach)
        self._placed = (info, buffer.cursor_position)
        self._jumped = False
