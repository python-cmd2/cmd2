"""How much of its row the line takes which command output is in the middle of.

A terminal does not start another row when a character has filled the last column. It waits for the
next character, and starts one for that. Moving the cursor away and back, as painting the toolbar
does, makes some terminals forget that they wait: tmux takes the next character for the last column,
and writes it over the one which is there. Nothing a program can ask at once tells whether a terminal
waits, so the columns are counted here, and the row is started for it.
"""

import re

from prompt_toolkit.utils import get_cwidth

#: Sequences which are not shown and leave the cursor in its column: CSI sequences, once those which move it
#: have been looked for, and strings such as a window title or a link
_NOT_SHOWN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[]P_][^\x07\x1b]*(?:\x07|\x1b\\)")

#: What can take the cursor to another column, other than text, a tab and a backspace
_CURSOR_MOVE = re.compile(r"\x1b\[[0-9;]*[`A-Iadefju]|\x1b\[[0-9;]*Z|\x1b[8DEMc]")

#: From here on, characters are mostly emoji. Terminals do not agree on the width of those which are made of several.
_FIRST_EMOJI = 0x1F000

_TAB_WIDTH = 8


class LineInProgress:
    """Counts the columns of the line which output has not ended yet."""

    def __init__(self) -> None:
        """Begin with an empty line."""
        self._width = 0
        # By how many columns the count can be wrong
        self._doubt = 0
        # Whether the command has put the cursor somewhere itself, so that the count says nothing
        self._is_unknown = False

    def clear(self) -> None:
        """Forget the line, as the cursor is at the start of another."""
        self._width = self._doubt = 0
        self._is_unknown = False

    def add(self, data: str, columns: int) -> None:
        """Take note of output, which can end the line and begin others.

        :param data: what is written, with no sequence in it which is not complete
        :param columns: how many columns the terminal has
        """
        start = max(data.rfind("\n"), data.rfind("\r")) + 1
        if start:
            self.clear()
        text = data[start:]
        if _CURSOR_MOVE.search(text):
            self._is_unknown = True
        if self._is_unknown:
            return
        text = _NOT_SHOWN.sub("", text)
        if text.isascii() and text.isprintable():
            self._width += len(text)
            return
        for character in text:
            if character == "\t":
                column = self._width % columns
                self._width += min(_TAB_WIDTH - column % _TAB_WIDTH, columns - 1 - column)
            elif character == "\b":
                self._width = max(0, self._width - 1)
            elif character >= " ":
                width = get_cwidth(character)
                if width == 0 or ord(character) >= _FIRST_EMOJI:
                    self._doubt += 2
                if width == 2 and self._width % columns == columns - 1:
                    # It does not fit in the last column, which stays empty
                    self._width += 1
                self._width += width

    def fills_its_row(self, columns: int) -> bool:
        """Whether the next character starts another row.

        :param columns: how many columns the terminal has
        """
        return not self._is_unknown and not self._doubt and self._width > 0 and self._width % columns == 0

    def may_fill_its_row(self, columns: int) -> bool:
        """Whether it cannot be told if the next character starts another row, because of characters of doubtful width.

        :param columns: how many columns the terminal has
        """
        if self._is_unknown or not self._doubt:
            return False
        # Whether the end of a row is among the columns where the cursor may be
        past_the_end = (self._width + self._doubt) % columns
        return self._width + self._doubt >= columns and past_the_end <= 2 * self._doubt
