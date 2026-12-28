"""How much of its row the line takes which command output is in the middle of.

A terminal does not start another row when a character has filled the last column. It waits for the
next character, and starts one for that. Moving the cursor away and back, as painting the toolbar
does, makes some terminals forget that they wait: tmux takes the next character for the last column,
and writes it over the one which is there. Nothing a program can ask at once tells whether a terminal
waits, so the columns are counted here, and the row is started for it.

Starting a row where the terminal does not wait would break the line in two. So this has to know as
well when it does not know: a line is lost when a command moves the cursor itself, or writes anything
which is not understood here, and is found again when the next one begins.
"""

import re
from typing import TYPE_CHECKING
from unicodedata import category

from prompt_toolkit.utils import get_cwidth

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Callable

#: Sequences which are not shown and leave the cursor in its column. CSI sequences which erase, scroll, set colors
#: or modes, or ask for something, but not the modes which move the cursor or have rows not wrap. Strings such as a
#: window title or a link. The choice of a character set and of the keypad's mode, and saving the cursor. Not what
#: begins with ESC #, which can fill the screen and move the cursor, or make the row's characters twice as wide.
_NOT_SHOWN = re.compile(
    r"\x1b\[(?!\?(?:\d+;)*(?:3|6|7|47|104[789])(?:;\d+)*[hl])[0-?]*[ -/]*[@JKPSTXchlmnpqt]"
    r"|\x1b[]P_][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b(?!#)[ -/]+[0-~]"
    r"|\x1b[7=>]|\x1b\[s"
)

#: The first character, if it is one which is shown
_SHOWN_FIRST = re.compile(rf"(?:{_NOT_SHOWN.pattern})*([^\x00-\x1f\x7f])")

_ZERO_WIDTH_JOINER = "\u200d"

#: Has the character before it shown as an emoji, which can take another column
_EMOJI_VARIATION = "\ufe0f"

_REGIONAL_INDICATORS = range(0x1F1E6, 0x1F200)
_SKIN_TONES = range(0x1F3FB, 0x1F400)

_TAB_WIDTH = 8

#: How much is kept of a line until it is known where that began. A terminal says so within the first few writes, or never.
_MOST_KEPT = 10_000


def first_shown(data: str) -> str:
    """Tell which character is shown first, if none before it moves the cursor.

    :param data: what is about to be written
    :return: the character, or nothing if data begins with anything else
    """
    found = _SHOWN_FIRST.match(data)
    return found[1] if found is not None else ""


class LineInProgress:
    """Follows the cursor along the line which output has not ended yet."""

    def __init__(self) -> None:
        """Begin with an empty line."""
        # How many columns the terminal had when the line was last looked at
        self._columns = 0
        self.clear()

    def clear(self) -> None:
        """Forget the line, as the cursor is at the start of another."""
        # Where the cursor may be, as the number of columns to the left of it. That is all of them in a row which is
        # full, where the terminal waits for the next character. Terminals do not agree on the width of characters
        # which belong together, but each does the same with all of a kind. So there is one place for every choice
        # of the kinds which this one may join, out of those that are in the line. There is none if the line is lost.
        self._places: dict[frozenset[str], int] = {frozenset(): 0}
        self._kinds: set[str] = set()
        self._last_cell = ""
        # What has been written of a line, as long as it is not known in which column that began
        self._kept: str | None = None

    def lose(self) -> None:
        """Know nothing of where the cursor is until the next line."""
        self.clear()
        self._places = {}

    def begin_in_unknown_column(self) -> None:
        """Begin a line where the cursor is, which is taken to be the first column until it is told."""
        self.clear()
        self._kept = ""

    def place(self, column: int, columns: int) -> None:
        """Tell where the line began, unless it has ended since.

        :param column: how many columns were to the left of the cursor
        :param columns: how many columns the terminal has
        """
        self._look_at_width(columns)
        kept, self._kept = self._kept, None
        if kept is None:
            return
        if column >= columns - 1:
            # A terminal gives the last column for a row which is full, too
            self.lose()
            return
        self.clear()
        self._places = {frozenset(): column}
        self._add_to_line(kept, columns)

    def add(self, data: str, columns: int) -> None:
        """Take note of output, which can end the line and begin others.

        :param data: what is written, with no sequence in it which is not complete
        :param columns: how many columns the terminal has
        """
        start = max(data.rfind("\n"), data.rfind("\r")) + 1
        if start:
            self.clear()
        self._look_at_width(columns)
        text = data[start:]
        if self._kept is not None:
            self._kept = self._kept + text if len(self._kept) + len(text) <= _MOST_KEPT else None
        self._add_to_line(text, columns)

    def _look_at_width(self, columns: int) -> None:
        """Lose the line if the terminal has another width than before: some wrap it again, and others do not.

        :param columns: how many columns the terminal has
        """
        if columns != self._columns:
            self._columns = columns
            if any(self._places.values()):
                self.lose()

    def _add_to_line(self, text: str, columns: int) -> None:
        """Follow the cursor over text which does not end the line.

        :param text: what is written
        :param columns: how many columns the terminal has
        """
        marked = _NOT_SHOWN.sub("\0", text)
        shown = marked.replace("\0", "")
        if "\x1b" in shown:
            self.lose()
        elif shown.isascii() and shown.isprintable():
            if shown:
                self._move(lambda place: (place + len(shown) - 1) % columns + 1)
                self._last_cell = shown[-1]
        else:
            for character in shown:
                self._add_character(character, columns)
        if marked.endswith("\0"):
            self._last_cell = ""

    def _move(self, move: "Callable[[int], int]") -> None:
        """Take the cursor from each place where it may be to another.

        :param move: tells for a place which one comes after it
        """
        self._places = {joined: move(place) for joined, place in self._places.items()}

    def _add_character(self, character: str, columns: int) -> None:
        """Follow the cursor over one character.

        :param character: the character
        :param columns: how many columns the terminal has
        """
        if character < " " or character == "\x7f":
            self._last_cell = ""
            if character == "\t":
                last = columns - 1
                self._move(lambda place: max(place, min(place + _TAB_WIDTH - place % _TAB_WIDTH, last)))
            elif character == "\b" and columns in self._places.values():
                # Some terminals go back from the last column, and others from the one after it
                self.lose()
            elif character == "\b":
                self._move(lambda place: max(place - 1, 0))
            return
        kind, width, width_if_joined = self._widths(character)
        if kind and kind not in self._kinds:
            self._kinds.add(kind)
            self._places |= {joined | {kind}: place for joined, place in self._places.items()}
        self._places = {
            joined: _place_after(place, width_if_joined if kind in joined else width, columns)
            for joined, place in self._places.items()
        }
        self._last_cell = self._last_cell + character if 0 in (width, width_if_joined) else character

    def _widths(self, character: str) -> tuple[str, int, int]:
        """Tell how many columns a character takes, after the one before it.

        :param character: a character which is not a control
        :return: its kind if terminals do not agree, its width, and its width on one which joins those of its kind
        """
        width = get_cwidth(character)
        if character == _EMOJI_VARIATION:
            return "variation", 0, 0 if get_cwidth(self._last_cell) == 2 else 1
        if self._last_cell.endswith(_ZERO_WIDTH_JOINER):
            return "sequence", width, 0
        if ord(character) in _SKIN_TONES:
            return "skin tone", width, 0
        if ord(character) in _REGIONAL_INDICATORS:
            return "flag", 2, 1
        if width == 0 and category(character) == "Mc":
            return "mark", 1, 0
        return "", width, width

    @property
    def last_cell(self) -> str:
        """What is in the last cell which was written, or nothing if anything else came after it."""
        return self._last_cell

    def fills_its_row(self, columns: int) -> bool:
        """Whether the next character starts another row.

        :param columns: how many columns the terminal has
        """
        self._look_at_width(columns)
        return set(self._places.values()) == {columns}

    def may_fill_its_row(self, columns: int) -> bool:
        """Whether it cannot be told if the next character starts another row, because of characters of doubtful width.

        :param columns: how many columns the terminal has
        """
        self._look_at_width(columns)
        return columns in self._places.values() and not self.fills_its_row(columns)


def _place_after(place: int, width: int, columns: int) -> int:
    """Tell where the cursor is after a character.

    :param place: how many columns were to the left of the cursor
    :param width: how many columns the character takes
    :param columns: how many columns the terminal has
    :return: how many columns are to the left of the cursor
    """
    if place + width > columns:
        # It goes on the next row. A wide one leaves the last column empty if only that is left.
        place = 0
    return min(place + width, columns)
