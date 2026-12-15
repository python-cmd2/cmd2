"""A pager view hosted by the main prompt-toolkit application."""

import re
import threading
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from functools import lru_cache, partial
from itertools import accumulate

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import has_focus, is_searching, to_filter
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.formatted_text.base import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.bindings import search
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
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
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.search import SearchDirection, SearchState, start_search
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import SearchToolbar, TextArea

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# A sequence which sets the style of the text after it. It begins with characters which can
# be searched for quickly, which matters in a text with one or more of these on every line.
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
# Everything else prompt-toolkit's ANSI parser takes out of the text, in the order it reads.
_OTHER_ESCAPE_RE = re.compile(
    # A style sequence which begins with the one-character introducer.
    r"\x9b[0-9;]*m"
    # Any other control sequence, or one the text ends in the middle of.
    r"|(?:\x1b\[|\x9b)[0-9;]*(?:[^0-9;m]|\Z)"
    # An escape which begins no control sequence, and the character after it.
    r"|\x1b(?:[^\[]|\Z)"
    # Readline's zero-width markers and what is between them.
    r"|\x01[^\x02]*(?:\x02|\Z)"
)
_RESETS = ("\x1b[0m", "\x1b[m")
# How many lines keep their fragments. A screen shows far fewer.
_PARSED_LINES = 1024
# How many lines keep the rows they wrap onto.
_MEASURED_LINES = 1024

# What the terminal reports and what the mouse does, which come as keys and are prompt-toolkit's to handle.
_NOT_TYPED = frozenset({Keys.CPRResponse, Keys.Vt100MouseEvent, Keys.WindowsMouseEvent, Keys.ScrollUp, Keys.ScrollDown})


def _other_escape(match: re.Match[str]) -> str:
    """Return what prompt-toolkit's parser leaves in the text for an escape which sets no style."""
    sequence = match.group()
    if sequence[0] == "\x9b" and sequence[-1] == "m":
        return "\x1b[" + sequence[1:]
    if sequence[0] != "\x01" and sequence[-1] == "C":
        # Cursor forward is written as that many spaces.
        count = sequence[2:-1] if sequence[0] == "\x1b" else sequence[1:-1]
        return " " * min(int(count.split(";")[0] or 0), 9999)
    return ""


def _styled_and_plain(text: str) -> tuple[str, str]:
    """Return captured output with no escapes but those which set styles, and with none at all.

    Both drop the trailing newline which ends the last line.
    """
    # prompt-toolkit's ANSI parser does not handle OSC sequences, including Rich
    # hyperlinks. Remove their metadata while retaining visible text and SGR styles.
    styled = _OSC_RE.sub("", text).removesuffix("\n")
    plain = _SGR_RE.sub("", styled)
    if "\x1b" in plain or "\x9b" in plain or "\x01" in plain:
        # Rare, and slow to look for, so not looked for until there is one.
        styled = _OTHER_ESCAPE_RE.sub(_other_escape, styled)
        plain = _SGR_RE.sub("", styled)
    return styled, plain


def text_columns(columns: int) -> int:
    """Return how many columns of a line a Pager shows on one row of a window.

    That is one fewer than the window has. prompt-toolkit ends every line of a buffer with a
    space, as a place for the cursor after it. A line as wide as the window wraps for that
    space alone, which leaves an empty row under it. Chopped, it scrolls a column sideways
    once the cursor is at its end.

    :param columns: how many columns the window has
    """
    return max(1, columns - 1)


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
    # A window draws a control character as more than one character.
    drawn = Char.display_mappings
    starts = [0]
    used = 0
    for column, char in enumerate(text):
        size = get_cwidth(drawn.get(char, char))
        if used + size > width:
            starts.append(column)
            used = 0
        used += size
    return starts


def output_fits(text: str, columns: int, rows: int, *, chop: bool) -> bool:
    """Check rendered line heights, including wrapping and wide Unicode characters.

    Measuring the text itself keeps output that needs no scrolling from paying for a
    Pager's widgets and key bindings, which would only be built to be thrown away.
    """
    plain = _styled_and_plain(text)[1]
    if plain.count("\n") >= rows:
        # Every line takes a row at least, so no line needs to be measured.
        return False
    lines = plain.split("\n")
    if chop:
        # Even one wide line needs a pager so its hidden columns remain
        # accessible through horizontal scrolling.
        return all(get_cwidth(line) <= columns for line in lines)
    # Count the rows a terminal wraps each line onto, which are the ones a Pager draws it on, without
    # building a control to ask on the UI thread.
    height = 0
    for line in lines:
        height += len(_row_starts(line, columns))
        if height > rows:
            return False
    return True


class _AnsiLexer(Lexer):
    """Preserve captured Rich styles while searching and scrolling plain text.

    prompt-toolkit's ANSI parser makes a fragment of every character, which for a long text
    takes seconds and hundreds of bytes for each character. So a line is parsed when it is
    asked for, which is when it is about to be shown.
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
        self._parsed = lru_cache(maxsize=_PARSED_LINES)(self._parse)

    def _parse(self, number: int) -> StyleAndTextTuples:
        return to_formatted_text(ANSI(self._styles_in_effect(number) + self._lines[number]))

    def _styles_in_effect(self, number: int) -> str:
        """Return the sequences which set the style a line starts in.

        Those are the ones since the text was last reset to no style. Rich resets after each
        piece of text it styles, so in its output nothing is in effect when a line starts.
        """
        if not self._starts:
            return ""
        start = self._starts[number]
        since = 0
        for reset in _RESETS:
            found = self._styled.rfind(reset, since, start)
            if found != -1:
                since = found + len(reset)
        return "".join(_SGR_RE.findall(self._styled, since, start))

    def lex_document(self, document: Document) -> Callable[[int], StyleAndTextTuples]:  # noqa: ARG002
        def get_line(number: int) -> StyleAndTextTuples:
            return self._parsed(number) if number < len(self._lines) else []

        return get_line


class _WrappedContent(UIContent):
    """What a window shows of a text, with each wrapped line as tall as the rows it is drawn on."""

    def __init__(self, content: UIContent, control: "_WrappedControl") -> None:
        """Take the place of the content a control made.

        :param content: what the control made
        :param control: the control, which measures the lines
        """
        super().__init__(
            get_line=content.get_line,
            line_count=content.line_count,
            cursor_position=content.cursor_position,
            menu_position=content.menu_position,
            show_cursor=content.show_cursor,
        )
        self._control = control

    def get_height_for_line(
        self,
        lineno: int,
        width: int,
        get_line_prefix: GetLinePrefixCallable | None,  # noqa: ARG002
        slice_stop: int | None = None,
    ) -> int:
        """Return how many rows a line takes, or how many of them it takes to show a column of it.

        A window asks for the second to scroll a line taller than it is no further than shows the
        cursor. prompt-toolkit answers with the rows the text before the cursor takes. That text ends
        on the row above when the cursor is on the first character of a row, which left a match found
        there just under the window. So the row that character is on is counted. The place after
        the end of a line is no character: there the text before it is what there is to show.

        :param lineno: the line
        :param width: how many columns the window has
        :param get_line_prefix: not used, since a pager's window gives its lines no prefix
        :param slice_stop: the column to show, or None for the whole line
        """
        starts = self._control.row_starts(lineno, width)
        if slice_stop is None:
            return len(starts)
        if slice_stop >= len(self._control.buffer.document.lines[lineno]):
            return max(1, bisect_left(starts, slice_stop))
        return bisect_right(starts, slice_stop)


class _WrappedControl(BufferControl):
    """Draws a pager's text, and measures its wrapped lines by the rows they are drawn on."""

    def __init__(self, buffer: Buffer, lexer: Lexer, search_buffer_control: SearchBufferControl) -> None:
        """Draw a buffer as a TextArea's own control does.

        :param buffer: the text
        :param lexer: what styles it
        :param search_buffer_control: where what to search for is typed
        """
        super().__init__(buffer=buffer, lexer=lexer, search_buffer_control=search_buffer_control, preview_search=True)
        self.row_starts = lru_cache(maxsize=_MEASURED_LINES)(self._measure)

    def _measure(self, number: int, width: int) -> Sequence[int]:
        """Return the column each row of a line starts at in a window of a width."""
        # The space is the one prompt-toolkit ends each line of a buffer with, as a place for the cursor after it.
        return _row_starts(self.buffer.document.lines[number] + " ", width)

    def create_content(self, width: int, height: int, preview_search: bool = False) -> UIContent:
        """Return what to show, as BufferControl makes it but for the heights of its lines."""
        return _WrappedContent(super().create_content(width, height, preview_search), self)


class Pager:
    """Scrollable, searchable output; the host supplies the persistent toolbar."""

    def __init__(self, text: str, *, chop: bool) -> None:
        """Build an independent view without creating an application or input reader."""
        self.closed = threading.Event()
        self.on_close: Callable[[], None] = self.closed.set
        self.chop = chop
        styled, plain = _styled_and_plain(text)
        self.search = SearchToolbar()
        lexer = _AnsiLexer(styled)
        self.text = TextArea(
            text=plain,
            lexer=lexer,
            read_only=True,
            wrap_lines=not chop,
            search_field=self.search,
            # A text which is submitted is emptied, as a prompt's is, unless whatever takes it says to keep it.
            accept_handler=lambda _buffer: True,
        )
        # A TextArea makes its own control, which takes a wrapped line for as tall as prompt-toolkit does.
        self._control = _WrappedControl(self.text.buffer, lexer, self.search.control)
        self.text.control = self.text.window.content = self._control
        self.text.window.always_hide_cursor = to_filter(True)
        # The frame after which a key which scrolls last set the window's offsets, and where it put the cursor.
        self._placed: tuple[WindowRenderInfo, int] | None = None
        # Where a jump or a search left the cursor, once a key which scrolls has moved it from there.
        self._origin: int | None = None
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
        @bindings.add("escape", filter=focused, eager=True)
        @bindings.add("c-c", filter=focused)
        def close(event: KeyPressEvent) -> None:  # noqa: ARG001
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
            self._origin = None
            event.current_buffer.cursor_position = 0

        @bindings.add("G", filter=focused)
        @bindings.add("end", filter=focused)
        def last(event: KeyPressEvent) -> None:
            self._origin = None
            event.current_buffer.cursor_position = len(event.current_buffer.text)

        @bindings.add("/", filter=focused)
        def find(event: KeyPressEvent) -> None:  # noqa: ARG001
            self._origin = None
            start_search(direction=SearchDirection.FORWARD)

        @bindings.add("?", filter=focused)
        def find_backwards(event: KeyPressEvent) -> None:  # noqa: ARG001
            self._origin = None
            start_search(direction=SearchDirection.BACKWARD)

        @bindings.add("n", filter=focused)
        def next_match(event: KeyPressEvent) -> None:
            self._search_again(event.current_buffer, event.app.current_search_state)

        @bindings.add("N", filter=focused)
        def previous_match(event: KeyPressEvent) -> None:
            self._search_again(event.current_buffer, ~event.app.current_search_state)

        # Explicit search bindings also work when the main prompt uses Vi mode.
        bindings.add("enter", filter=is_searching)(search.accept_search)
        bindings.add("escape", filter=is_searching, eager=True)(search.abort_search)
        bindings.add("c-c", filter=is_searching)(search.abort_search)

        # prompt-toolkit's own bindings stay in effect whatever bindings an application is given, and one
        # of them for a key is preferred to the binding for any key above. For a text they move its cursor,
        # select some of it, submit it, start a search of their own and clear the screen. So every other
        # key is ignored by name, and at once, since some of them begin a sequence of keys which
        # prompt-toolkit has a binding for.
        used = {binding.keys for binding in bindings.bindings}
        for key in Keys:
            if key not in _NOT_TYPED and (key,) not in used:
                bindings.add(key, filter=focused, eager=True)(ignore)

    def _search_again(self, buffer: Buffer, state: SearchState) -> None:
        """Go to the next match, counted from the last one for as long as that is shown.

        A search starts where the cursor is, and that is the last match until a key which scrolls
        moves the cursor to keep it in the window. A reader who scrolls a few rows to read around
        a match has not left it. One who has scrolled it out of the window is looking elsewhere,
        and the next match is then the first one past the edge of the window it left by.

        :param buffer: the pager's text
        :param state: what to search for, and in which direction
        """
        scrolled_to = buffer.cursor_position
        start = self._search_start(buffer)
        buffer.cursor_position = start
        buffer.apply_search(state, include_current_position=False)
        if buffer.cursor_position == start:
            # Nothing else matches. A cursor left outside the window would scroll it.
            buffer.cursor_position = scrolled_to
        else:
            self._origin = None

    def _search_start(self, buffer: Buffer) -> int:
        """Return where the next match is looked for from."""
        info = self.text.window.render_info
        if (
            info is None
            or self._origin is None
            or self._placed is None
            # A jump or a search has moved the cursor since it was scrolled.
            or self._placed[1] != buffer.cursor_position
        ):
            return buffer.cursor_position
        document = buffer.document
        origin_line, origin_column = document.translate_index_to_position(self._origin)
        first = last = self.text.window.vertical_scroll
        if origin_line < first:
            # The end of the line above the window, so that a match which begins the first line shown is not passed.
            return document.translate_row_col_to_index(first, 0) - 1
        rows = 0
        for number in range(first, document.line_count):
            rows += 1 if self.chop else info.get_height_for_line(number)
            if rows > info.window_height:
                break
            last = number
        if origin_line > last:
            return document.translate_row_col_to_index(last, len(document.lines[last]))
        # The line is shown, which is not to say that all of it is.
        edge = self._edge_passed(info, origin_line, origin_column)
        if edge is None:
            return self._origin
        # The column before, so that a match which begins at the edge is not passed.
        return document.translate_row_col_to_index(origin_line, edge) - 1

    def _edge_passed(self, info: WindowRenderInfo, number: int, column: int) -> int | None:
        """Return the edge of what is shown of a line which a column of it is beyond, or None if the column is shown.

        Chopped lines are scrolled sideways, and a line taller than the window is shown a window of rows at
        a time. Either way some of a line is shown without the rest.

        :param info: the last frame drawn
        :param number: a line the window shows
        :param column: a column of that line
        :return: the first column shown, if the column is before it; the one after the last column shown, if
                 the column is that one or after it
        """
        window = self.text.window
        if self.chop:
            line = self.text.document.lines[number]
            left = window.horizontal_scroll
            right = left + info.window_width
            offset = get_cwidth(line[:column])
            if left <= offset < right:
                return None
            return self._column_at_width(line, left if offset < left else right)
        starts = self._control.row_starts(number, info.window_width)
        row = bisect_right(starts, column) - 1
        # Only the first line shown can have rows above the window, and only a line taller than it has.
        top = window.vertical_scroll_2 if number == window.vertical_scroll else 0
        if row < top:
            return starts[top]
        if row >= top + info.window_height:
            return starts[top + info.window_height]
        return None

    @staticmethod
    def _column_at_width(line: str, width: int) -> int:
        used = 0
        for column, char in enumerate(line):
            if used >= width:
                return column
            used += get_cwidth(char)
        return len(line)

    def _scroll_page(self, event: KeyPressEvent, *, pages: float) -> None:
        info = self.text.window.render_info
        if info is not None:
            amount = max(1, int(max(1, info.window_height - 1) * abs(pages)))
            self._scroll(event, amount if pages > 0 else -amount)

    def _scroll(self, event: KeyPressEvent, rows: int) -> None:
        """Move what is shown by display rows, including within a line taller than the window.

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
            return 1 if self.chop else info.get_height_for_line(number)

        def is_tall(number: int) -> bool:
            return height(number) > info.window_height

        def last_row(number: int) -> int:
            """Return the last row of a line which scrolling can stop at.

            A line taller than the window is the only one shown, down to the row which puts its end
            at the bottom of the window.
            """
            return height(number) - (info.window_height if is_tall(number) else 1)

        shown = self._window_shows_cursor(buffer, info)
        self._leave(buffer)
        line = start = window.vertical_scroll if shown else document.cursor_position_row
        if shown and is_tall(line):
            row = window.vertical_scroll_2
        elif self.chop or line != document.cursor_position_row:
            row = 0
        else:
            # The window shows a line which fits in it from its first row. So the cursor counts the
            # rows of the first line which have been scrolled over, and the next line comes to the
            # top of the window when they all have been.
            row = bisect_right(self._control.row_starts(line, info.window_width), document.cursor_position_col) - 1
        row = min(row, last_row(line))

        target = row + rows
        if rows > 0:
            # A line which fits in the window is shown from its first row, so the rows of it which
            # have been scrolled over are on the screen still. They bring the next line to the top
            # sooner, and count for nothing past that. Counted on top of the rows asked for, they
            # would take the window past rows of the text which it has not shown.
            target = max(rows, min(target, height(line)))
        while target < 0 and line > 0:
            line -= 1
            target += height(line)
        if line < start - 1 and target > 0:
            # Scrolling back has ended inside a line, with others between it and what was shown.
            # The window shows a line which fits in it from its first row, which is further back,
            # and one which does not without anything after it. Either way the rows just before the
            # ones it showed until now would be passed. The line after is no further back than was
            # asked for.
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
            self._show_chopped(buffer, info, line, window.horizontal_scroll)
            return
        column = self._control.row_starts(line, info.window_width)[target]
        if is_tall(line):
            # The window shows a row of such a line first only if some of the text before
            # the cursor is on that row.
            column = min(column + 1, len(document.lines[line]))
        buffer.cursor_position = document.translate_row_col_to_index(line, column)
        window.vertical_scroll = line
        window.vertical_scroll_2 = target if is_tall(line) else 0
        self._placed = (info, buffer.cursor_position)

    def _scroll_horizontal(self, event: KeyPressEvent, direction: int) -> None:
        window = self.text.window
        info = window.render_info
        if info is None or not self.chop:
            return
        buffer = event.current_buffer
        shown = self._window_shows_cursor(buffer, info)
        self._leave(buffer)
        top = window.vertical_scroll if shown else buffer.document.cursor_position_row
        offset = max(0, window.horizontal_scroll + direction * max(1, info.window_width // 2))
        self._show_chopped(buffer, info, top, offset)

    def _leave(self, buffer: Buffer) -> None:
        """Note where the cursor is before scrolling moves it, if a jump or a search put it there."""
        if self._placed is None or self._placed[1] != buffer.cursor_position:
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
        drawn = info.ui_content.cursor_position
        return (drawn.y, drawn.x) == (buffer.document.cursor_position_row, buffer.document.cursor_position_col)

    def _show_chopped(self, buffer: Buffer, info: WindowRenderInfo, top: int, offset: int) -> None:
        """Show chopped lines from a line down, and from a column of them on.

        The window scrolls sideways no further than keeps the cursor in it, and the cursor can be
        no further right than its line ends. Chopped lines never wrap, so every row of the window
        is a line, and the cursor is hidden. So it goes to the first line shown which reaches the
        column, whichever row that is on. A title or a blank line then holds back neither the rows
        under it nor the ones which scroll past it. Where no line shown reaches the column, the end
        of the widest of them is as far as there is anything to scroll to.

        :param buffer: the pager's text
        :param info: the last frame drawn
        :param top: the first line to show
        :param offset: how many columns to scroll past
        """
        lines = buffer.document.lines
        widest, reach = top, -1
        for number in range(top, min(top + info.window_height, len(lines))):
            width = get_cwidth(lines[number])
            if width > reach:
                widest, reach = number, width
                if width >= offset:
                    break
        column = self._column_at_width(lines[widest], offset)
        buffer.cursor_position = buffer.document.translate_row_col_to_index(widest, column)
        self.text.window.vertical_scroll = top
        self.text.window.horizontal_scroll = get_cwidth(lines[widest][:column])
        self._placed = (info, buffer.cursor_position)
