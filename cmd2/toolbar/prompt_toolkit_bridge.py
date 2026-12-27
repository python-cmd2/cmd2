"""Prepare, commit and recover prompt-toolkit renderer frames.

Upstream's renderer emits while it thinks. It evaluates the layout, resolves styles, decides a
height, writes the difference against its own last screen, and updates a dozen fields as it
goes -- all inside one call. Two consequences shape this module.

**Emission has to be separated from preparation.** The render runs against a recorder, off the
terminal lock, and produces an ordered batch. The bridge revalidates that batch against the
current geometry, output, owner and terminal generations and only then replays it, inside one
transaction. A command write, a resize, a handoff or an owner change between those two moments
retires the batch without emitting a byte of it.

**Discarding the output is only half of discarding the frame.** The renderer advanced its own
state while preparing: ``_last_screen`` became a baseline for a frame the terminal never
received, and the mode flags -- bracketed paste, mouse, cursor-key mode, cursor shape -- latch
next to their emission. A latched flag never re-emits its sequence, so a full repaint does not
repair it. Recovery therefore does two things: it drops the diff baseline, and it re-establishes
a small, explicitly enumerated terminal-state contract, physically, and then tells the renderer
what is now true.

This is deliberately not a snapshot-and-restore of upstream's fields, and deliberately not a
call to upstream's ``reset()``: that emits operations of its own and rewrites available-height
bookkeeping. It is a narrow initialization contract tied to a qualified prompt-toolkit version,
and :mod:`tests.test_prompt_toolkit_bridge` holds it to that version by name.
"""

import asyncio
import re
import sys
from collections import deque
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from prompt_toolkit.data_structures import Point
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.renderer import CPR_Support
from prompt_toolkit.utils import get_cwidth

from .line_in_progress import LineInProgress, first_shown
from .output_recorder import OperationBatch, PreflightFacts, RecordingOutput
from .terminal_transaction import TerminalLock, assert_no_terminal_transaction

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Callable, Generator

    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding.key_processor import KeyProcessor
    from prompt_toolkit.renderer import Renderer

    from .terminal_display import TerminalDisplay


#: How many times the frame a prompt ends with is attempted. Each attempt is lost to something
#: which happened to the terminal while it was made, such as one more step of a window which is
#: being dragged, so there is nothing to be gained by many.
_LAST_FRAME_ATTEMPTS = 5

#: For how many seconds after a resize the terminal is taken to be resized still. iTerm2 changes its
#: screen at each step of a window which is being dragged, but tells of it only every 0.2 seconds.
_RESIZE_GOES_ON = 0.5

#: Whether the application's get_bottom_toolbar() is being called, in the thread which asks
_evaluates_content: ContextVar[bool] = ContextVar("evaluates_content", default=False)

#: Control that moves nothing the user can see: carriage returns, CSI sequences such as an SGR
#: reset, OSC sequences such as a window title, and the choice of a character set, which some
#: terminals' reset of the attributes begins with. Removed before deciding whether output ended
#: on a fresh line, so a reset emitted after the newline does not count as text on a new line,
#: and a write made only of control says nothing about the line at all. It matches one sequence
#: at a time. A pattern for a whole run of them at the end of the text would be tried again from
#: each sequence of every run, which takes a time that goes up with the square of its length.
_INVISIBLE_CONTROL = re.compile(r"\r|\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[ -/]+[0-~]")

#: What saves the cursor: DECSC, and the form of it which SCO's console had
_CURSOR_SAVE = re.compile(r"\x1b7|\x1b\[s")

#: What takes the cursor back to a row which may have been written on. CUU, CPL and RI say how far that is.
#: CUP, HVP, VPA and going back to a saved cursor do not.
_CURSOR_UP = r"\x1b\[(?P<rows>\d*)[AF]|\x1bM"
_CURSOR_ANYWHERE = r"\x1b\[[0-9;]*[Hfdu]|\x1b8"
_CURSOR_RETURN = re.compile(f"{_CURSOR_UP}|{_CURSOR_ANYWHERE}")

#: What output is made of, for following the cursor from row to row
_ROW_STEP = re.compile(
    rf"(?P<line_end>\n)|(?P<up>{_CURSOR_UP})|(?P<anywhere>{_CURSOR_ANYWHERE})"
    rf"|(?P<control>{_INVISIBLE_CONTROL.pattern})|(?P<text>[^\x00-\x1f]+)"
)

#: What can take the toolbar off the screen, or the scroll region away: erasing down to the end of the
#: screen or all of it, resetting the terminal or only its modes, and switching to the alternate screen
#: or back. Setting the region is another: see below.
_TOOLBAR_LOSS = re.compile(r"\x1b\[[02]?J|\x1bc|\x1b\[!p|\x1b\[\?(?:47|1047|1049)[hl]")

#: What sets the scroll region, or sets it back to the whole screen
_MARGINS = re.compile(r"\x1b\[(\d*);?(\d*)r|\x1bc|\x1b\[!p")

#: The start of a sequence which a write can end with, for the next write to finish. One which holds a
#: string, such as a window title, a link or a picture, goes on until it is ended by BEL or ST.
_SEQUENCE_START = re.compile(r"(\x1b[]P_])[^\x07\x1b]*(\x1b?)\Z|\x1b(?:\[[0-?]*[ -/]*|[ -/]+)?\Z")


class ReservedModeFailureError(RuntimeError):
    """Raised when reserved rendering cannot continue safely.

    The caller's answer to this is to release the reservation and fall back to compatibility
    rendering -- after the release, never before it. Continuing to emit into a terminal whose
    state cannot be established is how a prompt ends up drawn over committed output.
    """


@dataclass(frozen=True)
class Generations:
    """What a prepared frame was prepared against.

    Every field is something that changes where or how the frame's operations would land.
    Content is *not* here: a toolbar content change must never authorize an otherwise stale
    batch, so it is tracked separately.
    """

    #: The geometry snapshot's generation.
    geometry: int

    #: Identity of the output object the frame was recorded against.
    output: int

    #: Which UI owner prepared it.
    owner: int

    #: Bumped by every managed write, clear or handoff that reaches the terminal.
    terminal: int


@dataclass(frozen=True)
class PreparedRender:
    """One recorded frame and the generations it must still match to be emitted."""

    #: The operations to replay.
    batch: OperationBatch

    #: What the frame was prepared against.
    generations: Generations

    #: Whether the renderer was on the alternate screen before it prepared this frame. A
    #: full-screen frame enters it, and one which is not emitted has to leave the renderer
    #: believing what it did before.
    in_alternate_screen: bool

    #: Where the renderer had the cursor before it prepared this frame. It takes the frame's
    #: cursor as the terminal's while the frame is only prepared, and one which is not emitted
    #: has moved nothing.
    cursor_before: Point


@dataclass(frozen=True)
class TerminalModePolicy:
    """The modes the current owner wants established, evaluated on the UI thread.

    Resolving these runs application filters, so it happens before the transaction rather than
    between two writes to the terminal.
    """

    #: Whether mouse reporting should be on, per the renderer's filter.
    mouse_support: bool


class PromptToolkitBridge:
    """Binds one renderer to the reserved terminal, and owns what is known about it."""

    def __init__(self, renderer: "Renderer", display: "TerminalDisplay", lock: TerminalLock) -> None:
        """Bind to a renderer and the display that owns the reservation.

        :param renderer: the application's renderer
        :param display: the owner of the reservation and its geometry
        :param lock: the terminal transaction lock shared by all cmd2-controlled output
        """
        self._renderer = renderer
        self._display = display
        self._lock = lock
        self._owner_generation = 0
        self._terminal_generation = 0
        self._content_generation = 0
        self._in_flight: PreparedRender | None = None
        self._preparing = False
        # The renderer's screen as of the last committed frame. Preparation advances the
        # renderer's own ``_last_screen`` to a frame that may never be emitted, so this is the
        # baseline a managed write restores: not the uncommitted advance, and not a cleared
        # baseline that would force an erasing repaint over the output just written.
        self._committed_screen: Any = None
        self._needs_resynchronization = False
        self._reserved_emission_stopped = False
        self._redraw_pending = False
        self._redraw_scheduler: Callable[[], None] | None = None
        # The run of the application which last had a frame drawn, by the future it waits for
        self._drawn_run: asyncio.Future[Any] | None = None
        self._prompt_anchor: int | None = None
        # The row the prompt starts on by what the terminal last said of the cursor, and what was
        # known when it said so. The cursor is still where the renderer has it, counted from that
        # row, while neither has changed and no frame has been drawn.
        self._cursor_reported: tuple[int, Generations] | None = None
        self._resynchronization_reason: str | None = None
        # One entry per outstanding request, in the order they went out. An entry is ``None``
        # once the screen it asked about is gone: the reply is still coming, so the place has
        # to be kept, but nothing it says can be believed. The number is how many rows below the
        # start of the prompt the cursor was when the terminal was asked.
        self._pending_cpr: deque[tuple[Generations, int] | None] = deque()
        # The upstream methods this bridge wraps, by name. Kept after unbinding as well as
        # during: preparation calls the real render through this rather than the attribute,
        # which would re-enter the wrapper and never terminate -- and a wrapper somebody else
        # installed over ours may outlive the binding and still call in here.
        self._originals: dict[str, Any] = {}
        self._bound = False
        # What this bridge put in their place, so teardown can tell its own replacements from
        # something another caller installed afterwards.
        self._installed: dict[str, Any] = {}
        self._emission_stopped_handler: Callable[[BaseException], None] | None = None
        self._frame_committed_handler: Callable[[], object] | None = None
        self._band_lost_handler: Callable[[], object] | None = None
        self._render_attempted_handler: Callable[[], object] | None = None
        # Whether the last thing this bridge tried to emit actually reached the terminal, or
        # was a suppressed frame, which has nothing to emit. It is what lets after-render fire.
        self._last_emission_committed = False
        self._after_render_event: Any = None
        self._after_render_original: Any = None
        self._after_render_installed: Any = None
        self._render_suppressed = False
        self._unfinished_command_output = False
        # How many rows, from the cursor's down, may hold what has been written. None do once output
        # has ended a line, and one more does for each row the command then moves back up. It is 1
        # when nothing is known, as after a guest program, and an erase leaves it as it is.
        self._rows_written_on = 1
        # Whether the cursor's column, once it is known, is to say if a line is in progress
        self._cursor_column_awaited = False
        # Whether a command display ran for as long as the last command did, so that all of its output is known of
        self._output_was_seen = False
        # Whether the last prompt to begin has yet to find out if there is a line in progress
        self._line_is_unknown = False
        # Whether the cursor is in a prompt. It is at the start of a row otherwise, unless something
        # which nothing here knows of has left a line unfinished.
        self._prompt_is_drawn = False
        self._key_processor: KeyProcessor | None = None
        self._command_saved_the_cursor = False
        self._line_in_progress = LineInProgress()
        # Until when the terminal may have been resized again without anything here knowing of it
        self._may_be_resized_until = 0.0
        # The start of a sequence, if the last write ended with one, without what a string in it holds
        self._sequence_start = ""

    # -- what is known ---------------------------------------------------------------------

    @property
    def needs_resynchronization(self) -> bool:
        """Whether recovery is owed before another frame may be prepared."""
        return self._needs_resynchronization

    @property
    def reserved_emission_stopped(self) -> bool:
        """Whether reserved rendering has been abandoned after unrecoverable failure."""
        return self._reserved_emission_stopped

    @property
    def can_dispatch_input(self) -> bool:
        """Whether input and after-render notifications may consume the renderer's state.

        False from the moment a preparation starts: the renderer's mouse handlers, visible
        windows and cursor position describe a screen the terminal has not been shown, and
        they are provisional from the first layout callback -- not merely once the render
        call returns.
        """
        return not (
            self._needs_resynchronization or self._reserved_emission_stopped or self._preparing or self._in_flight is not None
        )

    @property
    def resynchronization_reason(self) -> str | None:
        """Why recovery is owed, for diagnostics, or ``None`` when none is."""
        return self._resynchronization_reason

    @property
    def in_flight(self) -> PreparedRender | None:
        """The frame prepared but not yet committed, if there is one."""
        return self._in_flight

    @property
    def redraw_pending(self) -> bool:
        """Whether a redraw has been requested and not yet served."""
        return self._redraw_pending

    @property
    def content_generation(self) -> int:
        """How many times the toolbar's content has been invalidated."""
        return self._content_generation

    @property
    def prompt_anchor(self) -> int | None:
        """The physical row the prompt is known to start on, or ``None``."""
        return self._prompt_anchor

    def generations(self) -> Generations:
        """Snapshot what a frame prepared now would have to match at commit.

        :return: the current generations
        """
        geometry = self._display.geometry
        return Generations(
            geometry=geometry.generation if geometry is not None else 0,
            output=id(self._display.output),
            owner=self._owner_generation,
            terminal=self._terminal_generation,
        )

    # -- invalidation ----------------------------------------------------------------------

    def set_redraw_scheduler(self, scheduler: "Callable[[], None]") -> None:
        """Install the callback that asks the UI owner for another frame.

        :param scheduler: called once per coalesced redraw request
        """
        self._redraw_scheduler = scheduler

    def note_managed_write(self, prompt_anchor: int | None = None, *, data: str | None = None) -> None:
        """Record that command output reached the terminal.

        In reserved mode command output goes straight to the terminal, below an empty command
        display and beside a toolbar pinned outside the scroll region. So a managed write
        changes what is *on* the terminal without changing what the command display would draw
        -- which is nothing -- and without moving the toolbar. The renderer's committed
        baseline still describes the empty command display correctly, and the next frame emits
        nothing through the renderer, because :meth:`set_render_suppressed` is set while the
        command display owns the terminal. The cursor stays where the output left it. A line
        in progress therefore survives, and the next write continues it.

        This is why a managed write must *not* recover here, and above all must not clear the
        baseline. Clearing it forces the next frame to repaint from scratch: the renderer homes
        the cursor and erases downward, and that erase lands on the very output just written --
        wiping a line still in progress, or scrolling the region to reserve space it does not
        need. What the write does need is to drop any frame prepared against the cursor it
        moved, and to bump the generation so a frame preparing concurrently cannot commit
        against the terminal as it was.

        The prompt's own origin is re-established when the prompt renders, by the cursor report
        prompt-toolkit requests for itself; the bridge does not need to guess it from here.

        :param prompt_anchor: the physical row the prompt now starts on, where a caller happens
            to know it. Passing nothing forgets any remembered origin rather than keeping a row
            the output has moved past.
        :param data: emitted command text, for deciding whether the next prompt needs a new line
        """
        self._terminal_generation += 1
        if data:
            self._examine_output(data)
        self._prompt_anchor = prompt_anchor
        # Only the frame in flight goes; it was prepared against the cursor and content this
        # write moved, so committing it would emit a stale frame. The renderer's baseline is
        # reset to the last committed screen -- not left as the advance a pending preparation
        # made, which the terminal never received, and not cleared, which would force the next
        # frame to erase down over the output just written.
        dropped, self._in_flight = self._in_flight, None
        self._renderer._last_screen = self._committed_screen
        if dropped is not None:
            # The renderer's cursor is likewise where the dropped frame would have left it.
            # The next frame moves from there, so it goes back to where it was before.
            self._renderer._cursor_pos = dropped.cursor_before
        if self._display.band_may_be_lost and not self.toolbar_has_to_wait:
            # What cannot be done now is done with the next frame
            with suppress(Exception):
                self._display.renew_region()
                if self._band_lost_handler is not None:
                    self._band_lost_handler()
        if not _evaluates_content.get():
            # The callback would be called for what it prints itself, and print again, without end
            self._request_redraw()

    @contextmanager
    def evaluating_content(self) -> "Generator[None]":
        """Have what the application's toolbar callback prints in the block not ask for another redraw."""
        token = _evaluates_content.set(True)
        try:
            yield
        finally:
            _evaluates_content.reset(token)

    def _examine_output(self, data: str) -> None:
        """Learn from command output where it has left the cursor, and what has become of the toolbar.

        :param data: the text which was written
        """
        # A sequence can be split between two writes, as by a program which writes a byte at a time
        written = self._sequence_start + data
        start = _SEQUENCE_START.search(written)
        self._sequence_start = ""
        if start is not None:
            # A string can be megabytes long, and only what begins and ends it matters
            self._sequence_start = start[1] + start[2] if start[1] else start[0]
            written = written[: start.start()]
        visible = _INVISIBLE_CONTROL.sub("", written)
        if visible:
            self._unfinished_command_output = not visible.endswith("\n")
            self._cursor_column_awaited = False
            self._display.terminal.cursor_was_moved = False
        if self._rows_written_on > 1 or _CURSOR_RETURN.search(written):
            self._follow_rows(written)
        elif visible:
            self._rows_written_on = 0 if visible.endswith("\n") else 1
        geometry = self._display.geometry
        if geometry is not None:
            self._line_in_progress.add(written, geometry.row_columns)
        else:
            # The window is too short for the toolbar, and the line is not followed meanwhile
            self._line_in_progress.lose()
        if _CURSOR_SAVE.search(written):
            self._command_saved_the_cursor = True
        if _TOOLBAR_LOSS.search(written):
            self._display.band_may_be_lost = True
        for margins in _MARGINS.finditer(written):
            top, bottom = (int(number or 0) for number in margins.groups())
            usable_rows = geometry.usable_rows if geometry is not None else 0
            is_whole_screen = top <= 1 and (bottom == 0 or bottom >= usable_rows)
            self._display.terminal.command_has_margins = not is_whole_screen
            if is_whole_screen:
                self._display.band_may_be_lost = True

    def _follow_rows(self, written: str) -> None:
        """Count the rows below the cursor which may have been written on, once a command has moved back up.

        :param written: the text which was written
        """
        geometry = self._display.geometry
        every_row = geometry.physical_rows if geometry is not None else sys.maxsize
        rows = self._rows_written_on
        for step in _ROW_STEP.finditer(written):
            if step.lastgroup == "line_end":
                rows = max(rows - 1, 0)
            elif step.lastgroup == "text":
                rows = max(rows, 1)
            elif step.lastgroup == "up":
                rows = min(rows + int(step["rows"] or 1), every_row)
            elif step.lastgroup == "anywhere":
                rows = every_row
        self._rows_written_on = rows

    def _start_the_next_row(self, data: str) -> None:
        """Go on to another row if output is about to, and the terminal may no longer know that it has to.

        An accent, or anything else which belongs to the character before it, needs that one to be the
        last which was written. So that is written again in its place.

        :param data: the text which is about to be written
        """
        geometry = self._display.geometry
        if (
            geometry is None
            or not self._display.terminal.cursor_was_moved
            or not self._line_in_progress.fills_its_row(geometry.row_columns)
            or self._sequence_start
        ):
            return
        first, last_cell = first_shown(data), self._line_in_progress.last_cell
        if first and get_cwidth(first) > 0:
            self._end_line()
            self._line_in_progress.clear()
        elif first and last_cell:
            self._display.output.write_raw(f"\x1b[{geometry.row_columns - get_cwidth(last_cell) + 1}G{last_cell}")
            self._display.output.flush()

    @property
    def has_unfinished_command_output(self) -> bool:
        """Whether the last visible command output stopped part-way through a line."""
        return self._unfinished_command_output

    @property
    def toolbar_has_to_wait(self) -> bool:
        """Whether painting the toolbar now would damage what the command which runs writes.

        It may still go back to where it saved the cursor. A terminal keeps one saved cursor, and
        painting the toolbar takes the place of it. How often the command goes back to it cannot be
        known, so this holds until a prompt or another program has the terminal, or it is resized.
        Going back once does not end it: a script saves the cursor once, and goes back for each step
        of the progress which it shows.

        Or it has written only the start of a sequence, and what comes next has to be the rest of it.
        Anything else ends the sequence, and the terminal then shows the rest as text.

        Or its line may fill the row, and holds characters which terminals do not agree on the width
        of. Whether to start another row for the next one cannot be told: see ``before_managed_write()``.
        """
        geometry = self._display.geometry
        return (
            self._command_saved_the_cursor
            or bool(self._sequence_start)
            or (geometry is not None and self._line_in_progress.may_fill_its_row(geometry.row_columns))
        )

    def forget_unfinished_command_output(self) -> None:
        """Drop the verdict about a line in progress: the cursor is no longer where it left it.

        A guest program that took the terminal, or an erase that cleared the screen, has moved
        the cursor since. The line the verdict described may well be finished by now, and
        adding a newline for it would push the next prompt down by a blank line. Output the
        guest itself left unfinished is not seen here -- it bypasses the serializer. Where the
        cursor is once the guest is done tells of it: see ``note_cursor_column``.
        """
        self._unfinished_command_output = False
        self._rows_written_on = 1
        self._command_saved_the_cursor = False
        self._sequence_start = ""
        self._line_in_progress.clear()

    def await_cursor_column(self) -> None:
        """Have the cursor's column say whether a line is in progress, as a command display starts.

        What was written while no display ran is not seen here: by a guest, a finalization hook,
        or the shell before the application started. It bypasses the serializer, and may have
        ended the last line known of here, or have begun one.
        """
        with self._lock.transaction("await the cursor's column"):
            self._cursor_column_awaited = True
            self._rows_written_on = 1
            self._line_in_progress.begin_in_unknown_column()

    def note_cursor_column(self, column: int) -> None:
        """Take the column the cursor was in as the command display started.

        Output which follows continues a line in progress there, and the next prompt or pager
        starts below it, as with a line which the command itself left unfinished.

        Output does not wait for the terminal's reply. If any has been visible since the display
        started, or the screen has been erased, what is known of that is right and the reply is
        out of date. It still says where the line began which that output is in.

        :param column: the one-based column
        """
        with self._lock.transaction("cursor column"):
            geometry = self._display.geometry
            if geometry is not None:
                self._line_in_progress.place(column - 1, geometry.row_columns)
            if self._cursor_column_awaited:
                self._cursor_column_awaited = False
                self._unfinished_command_output = column > 1

    def before_managed_write(self, data: str = "") -> None:
        """Have the rows of the toolbar out of the way of output which is about to be written.

        Called inside the writer's transaction, before emitting any command text.

        Retained pager-startup cells are removed before output can scroll them into history.

        The region is installed again if the terminal has been resized, which sets it back to the
        whole screen: a line written on the last row above the toolbar would move on to the
        toolbar's, and the next be written over it. Something else notices a resize too, but
        later, and on Windows as much as half a second later. Output which the terminal has
        taken but not yet shown when it is resized is beyond any help from here.

        A terminal can also be late to tell its new size. So for a moment after a resize the
        toolbar is cleared away before each write, and drawn again after it. Not if the command
        is still to go back to where it saved the cursor, since that would take the place of it,
        and not in the middle of a sequence which the command writes in pieces.

        Any of this moves the cursor away and back, as painting the toolbar does. A terminal can
        forget by that to start another row for the next character of a line which fills its row,
        so that is done for it.

        :param data: what is about to be written
        """
        self._display.clear_deferred_band()
        # What cannot be done now is done by the next frame. It is not the command's to fail for.
        with suppress(Exception):
            self.reconfigure_if_resized()
            has_to_wait = self.toolbar_has_to_wait or _CURSOR_SAVE.search(data)
            if monotonic() < self._may_be_resized_until and not has_to_wait:
                self._display.clear_band_for_output(cursor_row_is_fresh=self._rows_written_on == 0)
            self._start_the_next_row(data)

    def finish_command_output(self) -> None:
        """Start the next prompt on a fresh line if command output left one unfinished.

        The reserved erase deletes whole lines. Moving past a partial line before the
        prompt's first render preserves that line, including at the scrolling margin.
        """
        with self._lock.transaction("finish command output"):
            self._command_saved_the_cursor = False
            # Whatever starts here clears the rows below the cursor
            self._rows_written_on = 1
            # The region here is installed again as the prompt is drawn
            self._display.terminal.command_has_margins = False
            self._sequence_start = ""
            self._line_in_progress.clear()
            self._cursor_column_awaited = False
            if self._unfinished_command_output:
                self._end_line()
                self._unfinished_command_output = False

    def _end_line(self) -> None:
        """Move past a line in progress, to a row which can be erased. Called inside a transaction."""
        self._display.output.write_raw("\r\n")
        self._display.output.flush()
        self._prompt_anchor = None
        self._terminal_generation += 1

    def note_output_was_seen(self, seen: bool) -> None:
        """Record whether what a command wrote went through here, for as long as it ran.

        :param seen: False if the command's display did not run, or not until the end
        """
        self._output_was_seen = seen

    @property
    def line_is_unknown(self) -> bool:
        """Whether the last prompt to begin has yet to find out if there is a line in progress."""
        return self._line_is_unknown

    def begin_prompt(self) -> None:
        """Have the first frame of a prompt keep a line which the command left unfinished.

        A command which runs without its display writes straight to the terminal, and nothing here
        knows how that ended. A Windows console says at once where the cursor is. Any other terminal
        is asked, and the first frame waits for the reply. One which does not reply is not waited for.
        """
        self.finish_command_output()
        with self._lock.transaction("begin a prompt"):
            seen, self._output_was_seen = self._output_was_seen, False
            self._prompt_is_drawn = False
            self._line_is_unknown = False
            if seen:
                return
            if self._display.terminal.cursor_column() is not None:
                self._end_line_in_progress()
            elif self._can_report_cursor():
                self._line_is_unknown = True
                self.find_line_in_progress()

    def find_line_in_progress(self) -> None:
        """Have the first frame wait until the terminal has said where the cursor is."""
        self.forget_prompt_anchor()
        # They were asked for before the command wrote
        self._invalidate_pending_cursor_reports()
        self.require_resynchronization("how the last output ended is unknown")

    def _end_line_in_progress(self) -> None:
        """Move past a line which something left unfinished, on a console which says at once where the cursor is."""
        if not self._prompt_is_drawn and (self._display.terminal.cursor_column() or 1) > 1:
            self._end_line()

    def _can_report_cursor(self) -> bool:
        """Whether the terminal replies when it is asked where the cursor is.

        An output says that it answers for every terminal but a few. prompt-toolkit finds out about
        the others: its first request has gone unanswered then.
        """
        return self._display.output.responds_to_cpr and self._renderer.cpr_support is not CPR_Support.NOT_SUPPORTED

    def note_owner_change(self) -> None:
        """Record that a different UI owner now holds the terminal."""
        self._owner_generation += 1
        self._request_redraw()

    def note_geometry_change(self) -> None:
        """Record that the terminal's geometry changed under us."""
        self.require_resynchronization("the geometry changed")
        self._request_redraw()

    def note_content_change(self) -> None:
        """Record that the toolbar's content changed.

        This deliberately does not touch the generations a renderer batch is validated
        against: a content change is not a reason to emit a frame prepared against a terminal
        that has since moved on.
        """
        self._content_generation += 1

    def require_resynchronization(self, reason: str) -> None:
        """Mark that recovery is owed before anything else may be rendered.

        :param reason: why, for diagnostics
        """
        self._needs_resynchronization = True
        self._resynchronization_reason = reason
        self._retire()

    def set_frame_committed_handler(self, handler: "Callable[[], object]") -> None:
        """Install what to call after a frame has actually reached the terminal.

        Runs off the lock, for a committed frame and for one which was suppressed because the
        command display has nothing of its own to draw: see :meth:`set_render_suppressed`. It
        does not run for a frame which was prepared and not emitted. Upstream's own after-render event
        fires during preparation, when the frame exists only as a recording, so it cannot
        answer "has the user seen this".

        :param handler: called after each committed frame; its return value is ignored
        """
        self._frame_committed_handler = handler

    def set_band_lost_handler(self, handler: "Callable[[], object]") -> None:
        """Install what draws the toolbar again after a write which had to clear it away first.

        Runs inside the writer's transaction, so that nobody sees the rows empty. It must not call any
        of the application's code.

        :param handler: called after such a write; its return value is ignored
        """
        self._band_lost_handler = handler

    def set_render_attempted_handler(self, handler: "Callable[[], object] | None") -> None:
        """Install what to call after each render attempt, whatever came of it.

        Distinct from the committed-frame handler on purpose. "A frame reached the terminal"
        and "the renderer has been through a frame" are different facts, and something waiting
        for the display to start needs the second: a frame skipped while recovery is owed
        still means the application is running and rendering.

        :param handler: called after every render attempt, or ``None`` to remove it
        """
        self._render_attempted_handler = handler

    def set_render_suppressed(self, suppressed: bool) -> None:
        """Stop emitting the renderer's own frames while the command display owns the terminal.

        The command display has nothing of its own to draw in reserved mode: the toolbar is
        painted independently, and command output goes straight to the terminal. A renderer
        frame there would only reserve the usable height and scroll to claim it, moving the
        cursor off the line output is still writing. So while this is set, a render repaints
        the toolbar and reports the frame but emits nothing through the renderer, leaving
        command output and the cursor exactly as they are. It is set while the command display
        owns the terminal and cleared at the prompt, whose frames must render for real.

        :param suppressed: whether the renderer's frames are suppressed
        """
        self._render_suppressed = suppressed

    def set_emission_stopped_handler(self, handler: "Callable[[BaseException], None]") -> None:
        """Install what to call when reserved rendering has to be abandoned.

        The owner of the reservation is what runs here: rendering cannot resume until the rows
        have been given back and this bridge unbound, and only the owner can do either.

        :param handler: called once, when emission is abandoned, with the error it was abandoned
            for. The terminal's lock can be held then.
        """
        self._emission_stopped_handler = handler

    def stop_reserved_emission(self, error: BaseException) -> None:
        """Abandon reserved rendering after a failure that could not be cleaned up.

        :param error: what went wrong, for the owner to report
        """
        if self._reserved_emission_stopped:
            return
        self._reserved_emission_stopped = True
        self._retire()
        if self._emission_stopped_handler is not None:
            self._emission_stopped_handler(error)

    def set_prompt_anchor(self, physical_row: int) -> None:
        """Record the physical row the prompt starts on.

        :param physical_row: the one-based row
        """
        self._prompt_anchor = physical_row

    def forget_prompt_anchor(self) -> None:
        """Record that the prompt's origin is no longer known."""
        self._prompt_anchor = None

    def note_handoff(self, reason: str) -> None:
        """Record that another program has the terminal, or had it.

        The cursor is no longer in the prompt then. Counted from where the renderer had it, the
        prompt would be drawn that many rows above the cursor, over what the program printed.

        :param reason: why the next frame has to resynchronize, for diagnostics
        """
        self.forget_prompt_anchor()
        self._renderer._cursor_pos = Point(x=0, y=0)
        self.require_resynchronization(reason)

    def _request_redraw(self) -> None:
        """Ask the owner for another frame, coalescing repeated requests into one."""
        if self._redraw_pending:
            return
        self._redraw_pending = True
        if self._redraw_scheduler is not None:
            self._redraw_scheduler()

    def _retry_frame(self) -> None:
        """Ask for another frame from inside one which emitted nothing.

        Not through ``_request_redraw()``. A request made before this frame began is still
        marked pending, because only a frame which is drawn clears it. The scheduling which
        went with that request is what ran this frame, so a retry coalesced into it would
        never be scheduled at all: a frame of the built-in pager's which could not be prepared
        would not be followed by another until a key or a refresh timer caused one.
        """
        self._redraw_pending = True
        if self._redraw_scheduler is not None:
            self._redraw_scheduler()

    def _retire(self) -> None:
        """Drop the in-flight frame and the baseline it would have become."""
        self._in_flight = None
        self._renderer._last_screen = None

    # -- binding ---------------------------------------------------------------------------

    def bind(self, app: "Application[Any]") -> None:
        """Route the application's own renders through this bridge.

        prompt-toolkit renders from its event loop whenever it decides to, so intercepting is
        the only way those frames come under the transaction. The interception is installed on
        the renderer *instance* and removed again on the way out -- patching the class would
        change every renderer in the process, including ones cmd2 does not own.

        :param app: the application whose renders are being intercepted
        """
        if self._bound:
            return
        renderer = self._renderer
        replacements = {
            "render": self._render_through_bridge,
            "erase": self._erase_through_bridge,
            "clear": self._clear_through_bridge,
            # Upstream both asks for cursor reports and receives them: its own key binding
            # calls report_absolute_cursor_row when the reply arrives. Unrecorded, a request
            # would have its reply arrive uncorrelated and be discarded, leaving the prompt's
            # height unknown; unvalidated, a reply from inside the reserved band would set a
            # height of zero or less and never say so.
            "request_absolute_cursor_position": self._request_cursor_position_through_bridge,
            "report_absolute_cursor_row": self._report_cursor_row_through_bridge,
        }
        self._originals = {name: getattr(renderer, name) for name in replacements}
        self._installed = dict(replacements)
        self._bound = True
        self._key_processor = app.key_processor
        # Upstream fires this after ``render()`` returns, whatever the wrapper decided to do,
        # so a frame the bridge skipped would still tell everything waiting on a rendered
        # frame that one had happened -- including the command display's readiness signal.
        self._after_render_event = app.after_render
        self._after_render_original = app.after_render.fire
        self._after_render_installed = self._fire_after_render_through_bridge
        # As with the renderer's methods, this replacement belongs to this event object, not to
        # the class every application's events are built from.
        cast("Any", app.after_render).fire = self._after_render_installed
        for name, replacement in replacements.items():
            # Set by name so the replacement lands on this instance. Assigning the class
            # attribute would change every renderer in the process, including ones cmd2 does
            # not own.
            setattr(renderer, name, replacement)
        if self._redraw_scheduler is None:
            self._redraw_scheduler = app.invalidate

    def unbind(self) -> None:
        """Give the renderer its own methods back.

        Safe to call when nothing was bound: teardown reaches this from more than one place.
        """
        event, self._after_render_event = self._after_render_event, None
        if event is not None and getattr(event, "fire", None) == self._after_render_installed:
            cast("Any", event).fire = self._after_render_original
        self._after_render_installed = None

        self._bound = False
        installed, self._installed = self._installed, {}
        for name, original in self._originals.items():
            # Restored only where this bridge's replacement is still in place. Another caller
            # may have wrapped the renderer since -- for tracing, for a test -- and putting
            # the original back over theirs would silently undo it.
            if getattr(self._renderer, name, None) == installed.get(name):
                setattr(self._renderer, name, original)

    def _render_through_bridge(self, app: "Application[Any]", layout: Any, is_done: bool = False) -> None:
        """Prepare and commit one frame, telling anything waiting that an attempt was made.

        Unbound, this passes straight through. A wrapper installed over this one -- for
        tracing, for a test -- is left in place by :meth:`unbind` precisely because it is not
        ours to remove, and it goes on calling in here afterwards. The bridge is no longer the
        terminal's owner then, so the honest answer is upstream's own behaviour rather than an
        error.

        :param app: the application being rendered
        :param layout: the layout to render; upstream passes ``app.layout``
        :param is_done: whether this is the final frame of a prompt
        """
        if not self._bound:
            self._originals["render"](app, layout, is_done)
            return
        try:
            self._render_frame(app, layout, is_done)
        finally:
            if self._render_attempted_handler is not None:
                self._render_attempted_handler()

    def _render_frame(self, app: "Application[Any]", layout: Any, is_done: bool = False) -> None:
        """Prepare and commit one frame in place of upstream's direct render.

        Runs on the UI thread, which is where recovery's callbacks belong too, so an owed
        recovery is done here rather than deferred: a frame prepared before the terminal has
        been resynchronized would be diffed against a screen nobody has seen.

        :param app: the application being rendered
        :param layout: the layout to render; upstream passes ``app.layout``
        :param is_done: whether this is the final frame of a prompt
        """
        self._last_emission_committed = False
        if self._reserved_emission_stopped:
            # Abandoned, but the rows are still withheld until the owner releases them.
            # Rendering upstream directly from here would write outside the transaction and
            # into a terminal that is still reserved. Compatibility rendering follows the
            # release: once the owner has unbound this bridge, upstream's own render is back
            # on the renderer and nothing routes through here at all.
            return

        if is_done and not self._render_suppressed:
            self._last_emission_committed = self._draw_last_frame(app, layout)
            if self._last_emission_committed and self._frame_committed_handler is not None:
                self._frame_committed_handler()
            return

        self.reconfigure_if_resized()

        if self._needs_resynchronization:
            try:
                self.resynchronize()
            except ReservedModeFailureError as error:
                # Raised from here, this would climb out through upstream's redraw and end the
                # application: nothing above a render is placed to catch it. The failure is
                # the kind the error's contract describes -- release the reservation, then
                # render natively -- so it goes through the same door as every other
                # abandonment. The owner's handler gives the rows back and unbinds this
                # bridge; the redraw asked for afterwards is upstream's own, drawn by the
                # render this wrapper no longer stands in front of.
                self.stop_reserved_emission(error)
                app.invalidate()
                return
            if self._needs_resynchronization:
                # Recovery is waiting on the terminal to say where the cursor is. Drawing now
                # would guess at the origin, which is the thing recovery exists to avoid.
                return

        if self._render_suppressed:
            # The command display owns the terminal and has nothing of its own to draw. Its
            # toolbar is repainted here; a renderer frame is not emitted, so command output and
            # the cursor it left mid-line are untouched. The frame still counts as rendered, so
            # readiness and after-render fire as they would for any frame. It serves the redraw
            # which was asked for, and what is written from here on asks for another.
            self._last_emission_committed = True
            self._redraw_pending = False
            if self._frame_committed_handler is not None:
                self._frame_committed_handler()
            return

        try:
            prepared = self.prepare(app, layout, is_done=is_done)
        except Exception as error:
            if app.is_running and app.future is not self._drawn_run:
                # Without a bridge, the first frame is drawn before the application waits for
                # anything, and its error goes to whoever runs the application. Here it can have
                # had to wait for the terminal to say where the cursor is. Raised from there, it
                # would go to prompt-toolkit, which asks for Enter and draws the frame again: a
                # prompt which can never be drawn would never end.
                app.exit(exception=error)
                return
            raise
        if prepared is None or not self.commit(prepared):
            self._retry_frame()
            return
        self._drawn_run = app.future
        self._last_emission_committed = True
        if self._frame_committed_handler is not None:
            self._frame_committed_handler()

    def _draw_last_frame(self, app: "Application[Any]", layout: Any) -> bool:
        """Draw the frame a prompt ends with, which leaves the line that was typed on the screen.

        Any other frame which cannot be drawn is followed by one which can. This one is not: the
        application is over. Were it to wait for the terminal to say where the prompt starts,
        nothing would be left to draw it by the time the reply came, and the output of the command
        would go on the prompt's row in place of what was typed.

        It does not need to be told. The renderer begins this frame by moving from where it left
        the cursor to the start of the prompt and erasing what is there, and neither a resize nor
        an erase moves the cursor away from the text it is in.

        :param app: the application being rendered
        :param layout: the layout to render
        :return: whether the frame was emitted
        """
        if self._renderer.full_screen:
            # It would be gone with the alternate screen, which the renderer leaves right after it
            return False
        for _ in range(_LAST_FRAME_ATTEMPTS):
            self.reconfigure_if_resized()
            if self._needs_resynchronization:
                policy = self._desired_policy()
                with self._lock.transaction("resynchronize the last frame"):
                    if not self._reserved_emission_stopped:
                        self._establish(policy, self._usable_prompt_anchor(), draw_from_cursor=True)
            prepared = self.prepare(app, layout, is_done=True)
            if prepared is not None and self.commit(prepared):
                return True
        return False

    def reconfigure_if_resized(self) -> None:
        """Remeasure the physical terminal and re-establish the region if it changed size.

        The command display runs on its own thread, where the window-change signal cannot be
        delivered, so prompt-toolkit's size poll is the only notice a resize gives there --
        and the poll reads the reserved adapter, which reports the *virtual* size and goes on
        hiding the change until the region has been remeasured. At the main prompt the signal
        does fire, but its recovery reinstalls the region from the old geometry. Either way
        the remeasure has to happen on the render the poll or the signal drives, or the
        renderer wraps to a stale width and the toolbar paints at an obsolete row.

        The prompt origin is forgotten: a resize reflows the screen, so the remembered row is
        no longer where the prompt starts, and recovery re-establishes it from the terminal.

        A terminal that shrank below the two-row floor is released but still leased -- it is
        temporarily ineligible, not given up. When it grows back, its geometry is ``None`` yet
        the reservation must be reacquired, so a released-but-leased display is remeasured here
        too, distinct from a display whose loop has ended and holds no lease at all.
        """
        with self._lock.transaction("resize"):
            # Read in here: whoever had the lock can have dealt with the same resize
            geometry = self._display.geometry
            if geometry is None:
                # Released owner: the loop has ended and there is nothing to reacquire. A
                # display still holding its lease is only temporarily below the floor, and
                # reconfigure reinstalls the region once the terminal is eligible again.
                if self._display.lease_depth == 0 or not self._display.reconfigure():
                    return
            elif self._display.terminal.physical_size() == geometry.physical_size:
                return
            else:
                # While a command has the terminal, the row output has just moved on to may be
                # the old band's: the terminal dropped the scroll region when it was resized.
                self._display.reconfigure(cursor_row_is_fresh=self._render_suppressed and self._rows_written_on == 0)
        self._may_be_resized_until = monotonic() + _RESIZE_GOES_ON
        self.forget_prompt_anchor()
        # Installing the region has just taken the place of it, and the band is blank until it is painted
        self._command_saved_the_cursor = False
        # A prompt owes recovery: its origin has to be re-established from the terminal, and
        # its frame repainted. A command does not -- it owns the cursor and is still writing
        # to it, so a homing recovery would move the cursor off the line in progress. The
        # region has been reinstalled and the toolbar repaints itself against the new
        # geometry; the command's output and cursor are left exactly where they are.
        if not self._render_suppressed:
            self.note_geometry_change()

    def _fire_after_render_through_bridge(self) -> None:
        """Tell the application a frame was rendered, but only if one actually was.

        A skipped frame -- recovery owed and unfinished, a preparation refused, a commit
        retired -- emitted nothing. Everything downstream of this event believes a frame is on
        the screen: layout metadata is published from it, and the command display treats it as
        the signal that its first frame has been drawn.
        """
        if self._bound and not self._last_emission_committed:
            return
        self._after_render_original()

    def _request_cursor_position_through_bridge(self) -> None:
        """Let upstream ask for the cursor, and record the request if one went out.

        Upstream does not always emit one: in full-screen mode, and on backends that answer
        natively, it fills in the height and returns. Recording those would leave entries in
        the queue that no reply will ever consume, so what is recorded is what the renderer
        actually started waiting for.
        """
        renderer = self._renderer
        if not self._bound:
            self._originals["request_absolute_cursor_position"]()
            return
        with self._lock.transaction("cursor position request"):
            if self._reserved_emission_stopped:
                return
            generations = self.generations()
            outstanding = len(renderer._waiting_for_cpr_futures)
            self._originals["request_absolute_cursor_position"]()
            if len(renderer._waiting_for_cpr_futures) > outstanding:
                self._pending_cpr.append((generations, renderer._cursor_pos.y))

    def _report_cursor_row_through_bridge(self, row: int) -> None:
        """Take a reply upstream's key binding delivered, through the same validation.

        :param row: the one-based physical row the terminal reported
        """
        if not self._bound:
            self._originals["report_absolute_cursor_row"](row)
            return
        self.report_cursor_row(row, self._reported_column())

    def _reported_column(self) -> int:
        """Read the cursor's column from the reply whose row is being delivered.

        Upstream's key binding passes on only the row. The reply is a key press, which is still in
        the key processor's buffer while the binding runs.

        :return: the one-based column, or 1 if it cannot be told
        """
        keys = self._key_processor.key_buffer if self._key_processor is not None else []
        if not keys or keys[-1].key != Keys.CPRResponse:
            return 1
        return int(keys[-1].data[2:-1].split(";")[1])

    def _erase_through_bridge(self, leave_alternate_screen: bool = True) -> None:
        """Erase under the transaction, and treat what is left as unknown.

        An erase moves the cursor and clears the screen below it, so nothing may be diffed
        against what was there. Upstream's own ``reset()`` runs inside it, which is exactly the
        state the bridge must not inherit beliefs from.

        :param leave_alternate_screen: passed through to upstream
        """
        if not self._bound:
            self._originals["erase"](leave_alternate_screen)
            return
        # A resize can be the reason the renderer is erasing here (prompt-toolkit erases,
        # requests the cursor, then redraws). A terminal that resets its margins on resize would
        # make this bounded erase run against the whole screen, deleting lines and scrolling
        # the old toolbar row up into the output. Reinstalling the region for the new size
        # first -- which also clears the old band -- keeps the erase bounded.
        self.reconfigure_if_resized()
        if self._render_suppressed:
            # The command display owns the terminal and draws nothing of its own, so this
            # erase would only clear command output -- including a line left in progress. The
            # region has been reinstalled for the new size and the toolbar repaints itself;
            # the command's output stays, and its cursor with it.
            return
        self._last_emission_committed = False
        with self._lock.transaction("erase"):
            try:
                # A window resized and put back before its size was looked at above seems not to have
                # changed. The terminal has dropped the region all the same, and it can have moved the
                # prompt on to the toolbar's rows, where a cursor report is not accepted.
                self._display.renew_region()
                self._display.band_may_be_lost = True
                self._originals["erase"](leave_alternate_screen)
                self._last_emission_committed = True
            finally:
                # Recorded whether or not it finished. An erase that raised part-way has still
                # moved the cursor and cleared some of what was below it, and a stream cannot
                # say how much.
                # run_in_terminal also erases before handing output to its callback. Its
                # immediate redraw must wait for the post-output cursor report, rather than
                # recovering at the old prompt row and erasing the callback's output.
                self._screen_was_wiped("the renderer erased the screen")

    def _clear_through_bridge(self) -> None:
        """Clear under the transaction, and treat what is left as unknown.

        A clear also moves the prompt. Whatever row it started on, it is not that row now, so
        the remembered origin is forgotten rather than carried across -- recovery would
        otherwise place the next frame where the prompt used to be. Cursor reports already in
        flight describe the screen before the clear and are discarded with it.

        Unbound, this passes straight through, for the reason given on the render wrapper: a
        retired bridge is not the terminal's owner, and taking its lock or invalidating its
        state on someone else's behalf would be acting as one.
        """
        if not self._bound:
            self._originals["clear"]()
            return
        self._last_emission_committed = False
        with self._lock.transaction("clear"):
            try:
                self._originals["clear"]()
                self._last_emission_committed = True
            finally:
                self._screen_was_wiped("the renderer cleared the screen")

    def _screen_was_wiped(self, reason: str) -> None:
        """Forget what an erase or a clear has made untrue. Called inside its transaction.

        The prompt is not on the row it was remembered on. Cursor reports already in flight
        describe the screen as it was. The screen below the cursor is gone, and with it any
        line command output had in progress. And the next frame cannot be drawn as a
        difference from the last one.

        :param reason: why the next frame has to resynchronize, for diagnostics
        """
        self._prompt_anchor = None
        self._invalidate_pending_cursor_reports()
        self._unfinished_command_output = False
        self._cursor_column_awaited = False
        self._prompt_is_drawn = False
        self.require_resynchronization(reason)

    # -- prepare and commit ----------------------------------------------------------------

    def prepare(self, app: "Application[Any]", layout: Any = None, *, is_done: bool = False) -> PreparedRender | None:
        """Record a full renderer frame without emitting anything.

        :param app: the application to render
        :param layout: the layout to render; the application's own by default
        :param is_done: whether this is the final frame of a prompt
        :return: the prepared frame, or ``None`` if one cannot be prepared right now
        :raises Exception: what the application's layout, or a callback of it, raised
        """
        assert_no_terminal_transaction("preparing a renderer frame")
        if self._reserved_emission_stopped or self._needs_resynchronization or self._preparing or self._in_flight is not None:
            return None

        # One transaction, so a managed write or resize cannot land between reading the
        # terminal and recording which generation was read: facts and generations have to
        # describe the same terminal, or the batch is validated against one snapshot and
        # rendered from another.
        with self._lock.transaction("preflight"):
            facts = PreflightFacts.capture(self._display.output)
            generations = self.generations()

        recorder = RecordingOutput(facts)
        original = self._renderer.output
        self._renderer.output = recorder
        # Marked before the renderer is invoked, not after it returns. Layout, filter and
        # style callbacks run inside that call, and from the first of them the renderer's
        # state is provisional -- a second render or an input dispatch started from one of
        # them would consume a screen that does not exist.
        self._preparing = True
        render = self._originals.get("render", self._renderer.render)
        # A full-screen frame begins by entering the alternate screen, and the renderer marks
        # itself as there before anything is emitted.
        in_alternate_screen = self._renderer._in_alternate_screen
        # What the terminal was last sent, and where that left the cursor. The renderer takes
        # the frame it is about to prepare as both, whether or not the frame is emitted.
        last_screen, cursor = self._renderer._last_screen, self._renderer._cursor_pos
        try:
            render(app, app.layout if layout is None else layout, is_done)
        except Exception:
            self._forget_screen_switch(in_alternate_screen)
            self.require_resynchronization("preparing the frame raised")
            raise
        finally:
            self._renderer.output = original
            self._preparing = False

        with self._lock.transaction("publish"):
            # Checking and publishing are one step. Apart, they are two, and a writer that
            # abandons the reservation between them has its retirement overwritten by the
            # publication that follows -- leaving a frame in flight that nothing invalidated
            # and everything downstream believes is current.
            if self.needs_resynchronization or self.reserved_emission_stopped:
                # Something invalidated the terminal while the frame was being prepared -- an
                # erase from inside a layout callback, say, or a failure that abandoned the
                # reservation outright. Either way the operations are recorded against a
                # terminal that has moved on.
                self._retire()
                self._renderer._cursor_pos = cursor
                self._forget_screen_switch(in_alternate_screen)
                return None

            if self.generations() != generations:
                # A managed write landed while the frame was being prepared. It emits no
                # recovery of its own -- command output leaves the empty command display's
                # baseline correct -- but the frame was recorded against the cursor and content
                # that write moved, so it must not be published as current.
                #
                # Nor may it stay the renderer's baseline. The write put back the last
                # committed screen, but the renderer was still preparing and has since taken
                # this frame in its place. Diffed against a frame the terminal never received,
                # the next one would find nothing to draw where the two agree, and what is on
                # the terminal would stay as it was.
                self._in_flight = None
                self._renderer._last_screen, self._renderer._cursor_pos = last_screen, cursor
                self._forget_screen_switch(in_alternate_screen)
                return None

            prepared = PreparedRender(
                batch=recorder.batch(),
                generations=generations,
                in_alternate_screen=in_alternate_screen,
                cursor_before=cursor,
            )
            self._in_flight = prepared
            return prepared

    def commit(self, prepared: PreparedRender) -> bool:
        """Revalidate a prepared frame and, if it is still current, emit it.

        :param prepared: the frame to commit
        :return: whether the frame was emitted in full
        """
        assert_no_terminal_transaction("committing a prepared frame")
        with self._lock.transaction("commit", generation=prepared.generations.geometry):
            if not self._still_current(prepared):
                # It has moved nothing, and the renderer has taken its cursor for the terminal's
                self._renderer._cursor_pos = prepared.cursor_before
                self._forget_screen_switch(prepared.in_alternate_screen)
                return False
            replaying = False
            try:
                # Preparation may be expensive for a large pager. Its main-screen bar is
                # retained until this validated batch is ready to replace the screen.
                self._display.clear_deferred_band()
                replaying = True
                self._cursor_reported = None
                prepared.batch.replay(self._display.output)
                self._display.output.flush()
            except Exception:  # noqa: BLE001 - the terminal's state is now unknown
                # Not reported: the frame is drawn again once the terminal is in a known state.
                # A terminal which cannot be put into one has the reservation given up, and what
                # kept it from being is what is reported then. As far as can be told, the
                # cursor is where it was: a write which fails has most often sent nothing.
                self._renderer._cursor_pos = prepared.cursor_before
                if not replaying:
                    # None of the frame was sent, so the screen is the one it was before, and
                    # the renderer is told so. Left believing the frame's switch to the
                    # alternate screen had been made, it would draw the next frame without
                    # one, over the main screen.
                    self._forget_screen_switch(prepared.in_alternate_screen)
                    self.require_resynchronization("the retained toolbar could not be cleared")
                    self._attempt_cleanup()
                    return False
                # Some of the batch reached the terminal and some did not, and nothing here
                # knows where the boundary was. The frame is never replayed: a retry would
                # duplicate whatever already landed.
                self.require_resynchronization("a frame was only partly emitted")
                # That includes which screen the terminal is on, when the renderer believes
                # it is on the alternate one. A frame which switches does so first, so the
                # switch has probably been made, but a frame drawn on that belief when it is
                # wrong is drawn over the main screen. The main screen is made the known one
                # instead, and the next frame switches again.
                self._attempt_cleanup(leave_alternate_screen=self._renderer._in_alternate_screen)
                return False

        self._in_flight = None
        # The renderer's screen now matches what the terminal received. A managed write
        # restores this rather than the advance a later, uncommitted preparation would make.
        self._committed_screen = self._renderer._last_screen
        self._prompt_is_drawn = True
        self._redraw_pending = False
        return True

    def _forget_screen_switch(self, in_alternate_screen: bool) -> None:
        """Undo what preparing a frame told the renderer about the alternate screen.

        A full-screen frame begins by entering the alternate screen, and the renderer marks
        itself as there while the frame is only being prepared. A frame which is then not
        emitted did not switch screens. Left believing otherwise, the renderer would prepare
        the next frame without the switch, and draw it over the main screen.

        :param in_alternate_screen: whether the renderer was there before preparing the frame
        """
        renderer = self._renderer
        if renderer._in_alternate_screen and not in_alternate_screen:
            renderer._in_alternate_screen = False
            # What the frame drew was laid out for a screen the terminal never showed, so it
            # is no baseline for the frame which does switch.
            renderer._last_screen = None
            renderer._cursor_pos = Point(x=0, y=0)

    def _still_current(self, prepared: PreparedRender) -> bool:
        """Return whether a prepared frame still describes the terminal, inside the transaction.

        :param prepared: the frame about to be emitted
        """
        if prepared is not self._in_flight:
            # Already retired, or from a previous attempt. Replaying it would emit a frame
            # nothing has validated, and possibly emit it twice.
            #
            # Read here, after the terminal has been acquired: read before the wait, it
            # answers a question about a terminal somebody else still held, since a writer
            # can retire the batch while this call queues, changing neither the
            # generations nor the size.
            return False
        if self._needs_resynchronization or self._reserved_emission_stopped:
            # Not covered by the identity test above. Retirement clears the frame in
            # flight, but a preparation completing concurrently can publish a new one over
            # that retirement, and the frame it publishes matches on identity and on every
            # generation. What makes it uncommittable is the state of the terminal, so
            # that is what is asked.
            return False
        if self.generations() != prepared.generations:
            self.require_resynchronization("the terminal changed between preparing and committing")
            return False
        if prepared.batch.facts.size != self._display.output.get_size():
            # The generations can agree while the frame was laid out for a different
            # terminal -- the geometry is read once per snapshot, and the batch carries
            # what the renderer actually branched on. The frame's own facts are the last
            # word on whether it still fits.
            self.require_resynchronization("the frame was laid out for a different size")
            return False
        return True

    def _attempt_cleanup(self, *, leave_alternate_screen: bool = False) -> bool:
        """Bring the terminal back to a known state after a partial commit.

        :param leave_alternate_screen: whether the terminal may be on the alternate screen.
            It is sent back to the main one, which does nothing to a terminal already there
            but put the cursor where the main screen last saved it, and the renderer is told
            it is on the main screen whether or not that could be sent: believing so wrongly
            costs a switch too many, and the opposite costs the main screen.
        :return: whether a known state was re-established
        """
        try:
            output = self._display.output
            if leave_alternate_screen:
                try:
                    # Through the renderer's own output, as its own leaving would go. That is
                    # the adapter even while no region is installed, and the adapter knows
                    # whether the region was given up for this switch and is to be taken back.
                    self._renderer.output.quit_alternate_screen()
                finally:
                    # Before the owner is told of a failure, which can hand the renderer on
                    self._forget_screen_switch(False)
            output.reset_attributes()
            output.enable_autowrap()
            output.flush()
            self._display.reconfigure()
        except Exception as error:  # noqa: BLE001 - cleanup failing is itself the answer
            # Through the same door as every other abandonment, so the owner is told and can
            # give the rows back. Setting the flag here directly would stop emission while
            # leaving the reservation installed and the renderer bound -- and the later call
            # that would have notified now returns early, having found it already stopped.
            self.stop_reserved_emission(error)
            return False
        return True

    # -- recovery --------------------------------------------------------------------------

    def resynchronize(self) -> None:
        """Re-establish a known terminal state and a known prompt origin.

        Call this on the UI owner's thread: the mode policy is resolved from application
        filters, which need the application's context and must not run under the lock.

        :raises ReservedModeFailureError: if reserved rendering has stopped, or no prompt
            origin can be established at all
        """
        assert_no_terminal_transaction("resynchronizing the terminal")
        # Resolved before the terminal is taken: this runs application filters, which the
        # wait contract keeps off the lock.
        policy = self._desired_policy()

        with self._lock.transaction("resynchronize"):
            if self._reserved_emission_stopped:
                # Checked here rather than before the wait. Rendering can be abandoned while
                # this call queues for the terminal, and recovery would then write cursor and
                # mode sequences into a terminal nothing is allowed to emit to any more.
                raise ReservedModeFailureError("reserved emission has stopped; release before rendering again")
            if self._render_suppressed:
                # A guest may leave an unfinished output line at any column. The empty
                # command display needs its terminal modes restored, not a prompt origin.
                self._establish(policy, None)
                return
            # The origin is read *here*, not before the wait. Recovery can queue behind
            # another writer for as long as that writer holds the terminal, and what it does
            # in the meantime -- emitting output, moving the prompt, resizing -- is exactly
            # what changes where the prompt now starts. An origin read beforehand describes a
            # terminal somebody else still owned.
            origin = self._usable_prompt_anchor()
            if origin is None:
                # Read inside the same transaction, for the same reason: the console is asked
                # where the cursor is *now*, and now has to be while nobody else can move it.
                origin = self._native_prompt_origin()
                if origin is not None:
                    # Remembered as a reply's row would be: the next recovery that finds the
                    # terminal unchanged can start from it instead of asking again.
                    self._prompt_anchor = origin
            if origin is None:
                can_report = self._can_report_cursor()
            else:
                self._establish(policy, origin)
                return

        if not can_report:
            raise ReservedModeFailureError("the prompt's origin is unknown and the terminal does not report its cursor")
        # The reply establishes the origin. Recovery stays owed until it arrives; guessing
        # would repaint the prompt over committed output.
        self.request_cursor_position()

    def _establish(self, policy: TerminalModePolicy, origin: int | None, *, draw_from_cursor: bool = False) -> None:
        """Put the terminal into the known state, from inside the transaction.

        Recovery is marked complete here rather than after the lock is given back: whoever
        takes the terminal next must not find a recovery still owed against work that has
        already been done.

        :param policy: the mode policy to establish
        :param origin: the prompt's physical row, or ``None`` to leave the cursor where it is
        :param draw_from_cursor: whether a frame is to be drawn even if ``origin`` is ``None``,
            from where the renderer has the cursor
        """
        output = self._display.output
        if origin is not None:
            if self._cursor_reported == (origin, self.generations()):
                # The cursor is in the prompt, so it is sent to the start of that from where it is. A
                # window whose edge is dragged can have been resized again by the time the terminal
                # reads this, and have moved its text, with the cursor in it, to other rows. What was
                # the prompt's row can hold output then, and what is drawn next erases from there down.
                rows_down = self._renderer._cursor_pos.y
                output.write_raw(f"\r\x1b[{rows_down}A" if rows_down else "\r")
            else:
                output.write_raw(f"\x1b[{origin};1H")
        # Upstream enables bracketed paste on every render and latches a flag beside the
        # emission, so the policy here is not conditional: it is on, and the flag is made
        # to agree with an enable that actually reached the terminal.
        output.enable_bracketed_paste()
        if policy.mouse_support:
            output.enable_mouse_support()
        else:
            output.disable_mouse_support()
        output.reset_cursor_key_mode()
        output.reset_attributes()
        output.enable_autowrap()
        output.reset_cursor_shape()
        output.show_cursor()
        output.flush()
        self._needs_resynchronization = False
        self._resynchronization_reason = None
        self._in_flight = None
        # What the terminal was just told, which the renderer never looks at again. It turns off as
        # it stops only what it knows to be on, and whatever has the terminal next would find the
        # rest still on. That goes for the command display too, which draws nothing.
        self._renderer._bracketed_paste_enabled = True
        self._renderer._mouse_support_enabled = policy.mouse_support
        self._renderer._cursor_key_mode_reset = True
        if origin is not None or draw_from_cursor:
            self._initialize_renderer(origin)

    def _usable_rows(self) -> int:
        """How many rows the application may use right now.

        :return: the usable height
        """
        geometry = self._display.geometry
        if geometry is not None:
            return geometry.usable_rows
        return int(self._display.output.get_size().rows)

    def _usable_prompt_anchor(self) -> int | None:
        """Return the remembered prompt origin, if it is still inside the usable region.

        A remembered row survives a resize that the row does not: after the terminal shrinks,
        row 20 may be inside the reserved band or off the screen entirely. Rendering from
        there would put the prompt in the toolbar's rows, so an anchor that no longer fits is
        forgotten and re-established rather than trusted.

        :return: the anchor, or ``None`` if there is none or it is out of range
        """
        anchor = self._prompt_anchor
        if anchor is None:
            return None
        if not 1 <= anchor <= self._usable_rows():
            self._prompt_anchor = None
            return None
        return anchor

    def _native_prompt_origin(self) -> int | None:
        """Read the prompt's origin from a backend that reports the cursor synchronously.

        Windows never answers a cursor-position report -- its output says so by design -- but
        the console API says where the cursor is, at once. That is the same fact a report
        would carry, so it is held to the same rule: a row inside the reserved band is a
        failure, not an origin to render from. Recovery cannot ask again and get a different
        answer, as it can wait for another reply, so here it is refused outright and the owner
        falls back to compatibility rendering.

        A prompt of several lines starts above the row its cursor is on, by as many rows as the
        renderer put the cursor below it.

        :return: the one-based physical row, or ``None`` if the backend cannot report it
        :raises ReservedModeFailureError: if the reported row is outside the usable region
        """
        self._end_line_in_progress()
        row = self._display.terminal.cursor_row()
        if row is None:
            return None
        usable = self._usable_rows()
        if not 1 <= row <= usable:
            raise ReservedModeFailureError(f"the terminal reports the cursor on row {row}, outside the usable rows 1-{usable}")
        return max(1, row - self._renderer._cursor_pos.y)

    def _desired_policy(self) -> TerminalModePolicy:
        """Evaluate the current owner's mode policy, off the terminal lock.

        :return: the policy to establish
        """
        return TerminalModePolicy(mouse_support=bool(self._renderer.mouse_support()))

    def _initialize_renderer(self, origin: int | None) -> None:
        """Tell the renderer what the terminal now is.

        This is the version-specific half of recovery. Each assignment answers a field that
        upstream advances during rendering and never re-checks: the diff baseline and its size
        and style, the believed cursor position that a full repaint moves *from*, the mouse
        handlers a discarded frame published, and the available-height bookkeeping that a visible
        toolbar says nothing about.

        :param origin: the physical row the cursor was just placed on, or ``None`` if it was left
            where the renderer has it
        """
        renderer = self._renderer
        # Cleared rather than set: the shape was reset physically, and clearing the cache is
        # what makes the next frame establish the application's own shape again.
        renderer._last_cursor_shape = None
        renderer._last_screen = None
        renderer._last_size = None
        renderer._last_style = None
        renderer.mouse_handlers = MouseHandlers()
        if origin is None:
            return
        renderer._cursor_pos = Point(x=0, y=0)
        # Not zero. The cursor was just placed on a known row inside the usable region, so the
        # height below it is known by the same arithmetic a cursor-position reply would give:
        # zeroing it would leave the prompt's height unknown while input was allowed to
        # resume, which is the invalid state recovery exists to leave behind.
        renderer._min_available_height = self._usable_rows() - origin + 1

    # -- cursor position reports -----------------------------------------------------------

    def request_cursor_position(self) -> bool:
        """Ask the terminal where the cursor is, in its own transaction.

        The request is never emitted inside another transaction. A paint temporarily occupies
        the band and restores the cursor afterwards; a request made in the middle of one would
        be answered with the painter's cursor, not the prompt's.

        :return: whether a request was emitted
        """
        assert_no_terminal_transaction("requesting a cursor position report")
        output = self._display.output
        if not output.responds_to_cpr:
            return False
        with self._lock.transaction("cursor position request"):
            if self._reserved_emission_stopped:
                # Recovery gives the terminal back before asking for it again to send this
                # request, so emission can be abandoned in between. Checked here for the same
                # reason recovery checks it here: before the wait, the answer describes a
                # terminal somebody else still held.
                return False
            # Recorded here, not before the wait. A managed write can land while this call
            # queues for the terminal, and a request stamped with the generations from before
            # that write would have its own reply rejected as stale.
            #
            # The whole generation tuple, not just the geometry: the terminal samples the
            # cursor when it processes the request, so output written afterwards moves the
            # very thing the reply describes.
            #
            # And how far down the prompt the cursor is, for the same reason. A frame can be
            # drawn before the reply is in, and moves the cursor away from where it was sampled.
            asked = (self.generations(), self._renderer._cursor_pos.y)
            output.ask_for_cpr()
            output.flush()
            self._pending_cpr.append(asked)
            # As the renderer does for a request of its own, so that an application which ends
            # goes on reading until the reply is in. Unread, it would be echoed over the output
            # of the command, or be taken for something typed. Without a loop nothing waits.
            with suppress(RuntimeError):
                self._renderer._waiting_for_cpr_futures.append(asyncio.get_running_loop().create_future())
        return True

    def report_cursor_row(self, row: int, column: int = 1) -> bool:
        """Take a cursor-position reply, in physical coordinates.

        Replies carry no generation on the wire, so they are correlated by order against the
        requests this bridge made. A reply from before a geometry change describes a screen
        that no longer exists and must not satisfy the request made after it. Requests whose
        screen has since been cleared away are kept in the queue but marked: their replies are
        still coming and still have to be consumed in order, and none of them can be believed.

        A reply is stale when anything about the terminal has changed since the request went
        out -- a resize, an owner change, or managed output that moved the cursor the terminal
        was about to sample.

        A row inside the reserved band is refused here because upstream does not: it would
        compute ``U - r + 1``, which is zero at the first reserved row and negative below it,
        and would leave the prompt's height silently invalid rather than raising.

        Validating the reply and publishing the origin it establishes happen in one terminal
        transaction. Split, they are two steps a managed write can land between: the reply
        passes as current, the write moves the prompt, and the anchor it just recorded is then
        overwritten by a row that is no longer where the prompt is. Managed output reaches the
        terminal inside this same lock, so a reply validated here cannot be overtaken by one.

        Completing the renderer's own pending report only schedules its callbacks on the event
        loop, which is not a wait and dispatches no application code, so it belongs inside the
        transaction with the decision it settles.

        A prompt of several lines starts above the row its cursor is on, by as many rows as the
        renderer had put the cursor below it.

        A cursor which is not in the first column, while no prompt is drawn, is in a line which
        something left unfinished, such as a thread which printed above the prompt. The prompt goes
        below that line. Its first frame deletes the whole row which it starts on.

        :param row: the one-based physical row the terminal reported
        :param column: the one-based column
        :return: whether the reply was accepted and used
        """
        with self._lock.transaction("cursor position report"):
            if not self._pending_cpr:
                # Nothing outstanding: a late reply from a stream that was already drained. It
                # must not be allowed to answer a request that was never made.
                self._settle_renderer_cpr()
                return False
            # Popped whatever the outcome: replies correlate by order, so dropping one without
            # taking it off the queue would answer every later request with its predecessor.
            asked = self._pending_cpr.popleft()
            if asked is None or asked[0] != self.generations():
                self._settle_renderer_cpr()
                return False

            usable = self._usable_rows()
            if not 1 <= row <= usable:
                self._settle_renderer_cpr()
                # The terminal has moved the prompt there as it was resized. Room is made for the band
                # below it, or the answer would be the same each time the cursor is asked for again.
                self._display.renew_region()
                self._display.band_may_be_lost = True
                self.require_resynchronization(f"cursor position report row {row} is inside the reserved band")
                return False

            generations, rows_down = asked
            if column > 1 and not self._prompt_is_drawn and not self._render_suppressed:
                self._end_line()
                generations = self.generations()
                row = min(row + 1, usable)
            origin = max(1, row - rows_down)
            self._prompt_anchor = origin
            self._cursor_reported = (origin, generations)
            report = self._originals.get("report_absolute_cursor_row", self._renderer.report_absolute_cursor_row)
            report(origin)
            return True

    def _invalidate_pending_cursor_reports(self) -> None:
        """Mark every outstanding request unbelievable, without forgetting that it is coming.

        Used where the screen changed underneath the requests themselves. Emptying the queue
        would not stop the replies: they are already in the terminal's hands, and the next one
        to arrive would be matched against whatever request came *after* the change -- the
        oldest reply answering the newest question. The entries stay, marked, so each reply is
        still consumed in order and each one is refused.
        """
        self._pending_cpr = deque([None] * len(self._pending_cpr))

    def _settle_renderer_cpr(self) -> None:
        """Resolve one of the renderer's own pending reports, if it has any.

        A rejected reply still has to settle the bookkeeping it would have settled. Left
        pending, the renderer waits for a report that is never coming. And whatever is wrong with
        the reply, the terminal has answered. Two seconds after its first request the renderer
        takes one which has not for one which cannot, and says so in the command's output.
        """
        self._renderer.cpr_support = CPR_Support.SUPPORTED
        futures = self._renderer._waiting_for_cpr_futures
        if futures:
            futures.popleft().set_result(None)
