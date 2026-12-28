"""Terminal ownership, geometry generations and the bottom-row reservation.

The reservation is a property of the *physical* terminal, so everything here reads size
from the backend prompt-toolkit originally selected and never from the virtual adapter
layered over it. Sizing the region from a view that has already had the reservation
subtracted removes it twice, and the toolbar is then painted over by the last usable row.

Three responsibilities live here:

:class:`Geometry`
    One immutable snapshot per generation. ``usable_rows`` is derived rather than stored so
    that no caller can pass in a height with the reservation already removed.

:class:`PhysicalTerminal`
    The unwrapped source of true size, the writer of margin sequences, and the place where
    backend capability is decided. Capability is decided by backend identity, never by shell
    name, ``TERM``, or ``isinstance(output, Output)`` -- ``Windows10_Output`` is a
    *registered virtual* subclass of ``Output`` and satisfies that check without inheriting
    the interface, and legacy ``Win32Output`` satisfies it too while having no VT scroll
    margins at all.

:class:`TerminalDisplay`
    Acquisition, nested leases, idempotent release and restoration of the original binding.

The reservation is never installed below :data:`~cmd2.toolbar.scroll_region.MIN_USABLE_ROWS` usable
rows. That floor is total rather than degraded: a terminal silently ignores a degenerate
region and then scrolls straight through the reserved row, destroying the toolbar. Below the
floor the display releases and reports full geometry, and it reacquires when the terminal
grows back.
"""

from contextlib import suppress
from dataclasses import dataclass
from types import TracebackType
from typing import TYPE_CHECKING, Self

from prompt_toolkit.data_structures import Size

from .reserved_output import ReservedOutput
from .scroll_region import (
    MIN_USABLE_ROWS,
    cursor_restore_sequence,
    cursor_save_sequence,
    reset_scroll_region_sequence,
    scroll_region_sequence,
)
from .windows_output import keep_wrapping

if TYPE_CHECKING:  # pragma: no cover
    from prompt_toolkit.output import Output

#: Backends whose reserved-row support is qualified, by fully qualified class name. Membership
#: is deliberately explicit: an unrecognized backend gets compatibility behavior rather than
#: raw DECSTBM, because a wrong guess corrupts the user's screen rather than merely rendering
#: poorly.
_QUALIFIED_BACKENDS = frozenset(
    {
        "prompt_toolkit.output.vt100.Vt100_Output",
        "prompt_toolkit.output.windows10.Windows10_Output",
    }
)

#: Backends known *not* to support the reservation, with the reason reported by diagnostics.
_DISQUALIFIED_BACKENDS = {
    "prompt_toolkit.output.win32.Win32Output": "legacy Win32 console has no VT scroll margins",
    "prompt_toolkit.output.plain_text.PlainTextOutput": "plain-text output emits no control sequences",
    "prompt_toolkit.output.DummyOutput": "dummy output is not a terminal",
    "prompt_toolkit.output.base.DummyOutput": "dummy output is not a terminal",
}


def columns_before_wrapping(output: "Output") -> int:
    """Return how many columns the terminal fits on a row before it goes on in the next one.

    prompt-toolkit's Windows outputs report one column fewer than the console has, which keeps what
    prompt-toolkit draws out of the last column. Text written raw is wrapped by the console itself, at
    the width of its screen buffer.

    :param output: the output of the terminal
    :return: the number of columns, at least 1
    """
    screen_buffer_info = getattr(output, "get_win32_screen_buffer_info", None)
    columns = output.get_size().columns if screen_buffer_info is None else screen_buffer_info().dwSize.X
    return max(1, int(columns))


def _class_name(obj: object) -> str:
    """Build the fully qualified class name of an object.

    :param obj: the object to name
    :return: ``module.QualName`` for the object's type
    """
    cls = type(obj)
    return f"{cls.__module__}.{cls.__qualname__}"


@dataclass(frozen=True)
class Geometry:
    """An immutable snapshot of the terminal as one generation saw it.

    ``usable_rows`` is a derived property rather than a field. Storing it would let a caller
    supply a height that already had the reservation removed, which subtracts it twice: at 24
    physical rows with one reserved row every component must see 23 usable rows, never 22.
    """

    #: Monotonic generation counter; a new snapshot is a new generation, never a mutation.
    generation: int

    #: True viewport height, read from the unwrapped backend.
    physical_rows: int

    #: Terminal width. The band is laid out against this, so a width change is a new
    #: generation even when the height is unchanged.
    columns: int

    #: Rows withheld from the scroll region at the bottom of the screen.
    reserved_rows: int

    #: Columns which output fills before the terminal goes on in the next row, if that is not
    #: ``columns``. A Windows console has one more than prompt-toolkit draws in.
    columns_before_wrapping: int | None = None

    #: Identity of the screen buffer and viewport origin. A viewport-origin change invalidates
    #: the generation even when width and height are identical, because absolute row numbers
    #: then address different cells. ``None`` where the backend exposes no such notion.
    buffer_id: object = None

    @property
    def row_columns(self) -> int:
        """How many columns of output a row holds."""
        return self.columns_before_wrapping or self.columns

    @property
    def usable_rows(self) -> int:
        """Rows available to the application, excluding the reservation."""
        return self.physical_rows - self.reserved_rows

    @property
    def is_eligible(self) -> bool:
        """Whether this geometry leaves enough room to install a reservation at all."""
        return self.reserved_rows >= 1 and self.usable_rows >= MIN_USABLE_ROWS

    @property
    def virtual_size(self) -> Size:
        """The size the application is shown while the reservation is installed."""
        return Size(rows=self.usable_rows, columns=self.columns)

    @property
    def physical_size(self) -> Size:
        """The true size of the terminal, reservation included."""
        return Size(rows=self.physical_rows, columns=self.columns)


class PhysicalTerminal:
    """The unwrapped backend: true geometry, margin operations and capability selection.

    This never consults the virtual adapter. Its whole purpose is to be the one place that
    still sees the terminal as it really is.
    """

    def __init__(self, output: "Output") -> None:
        """Bind to the backend prompt-toolkit selected.

        :param output: the original, unwrapped output object
        :raises TypeError: if handed an adapter rather than a real backend, which would make
            every size reading a reservation short
        """
        if getattr(output, "is_reserved_adapter", False):
            raise TypeError("PhysicalTerminal must wrap the original backend, not the reserved adapter")
        self._backend = output
        self._output = keep_wrapping(output)
        #: Whether the cursor has been moved away and back since the last output. A terminal can have
        #: forgotten by that to start another row for the next character of a line which fills its row.
        self.cursor_was_moved = False
        #: Whether the command which runs has set a scroll region of its own in place of the one here
        self.command_has_margins = False

    @property
    def backend(self) -> "Output":
        """The original backend object, which the application was given."""
        return self._backend

    @property
    def output(self) -> "Output":
        """What to write to the terminal through: the backend, except for how a Windows console is flushed."""
        return self._output

    @property
    def backend_name(self) -> str:
        """Fully qualified class name of the selected backend."""
        return _class_name(self._backend)

    def capability(self) -> tuple[bool, str]:
        """Decide whether this backend supports a reserved row, and say why.

        :return: whether the reservation is supported, and a reason suitable for diagnostics
        """
        name = self.backend_name
        if name in _DISQUALIFIED_BACKENDS:
            return False, _DISQUALIFIED_BACKENDS[name]
        if name in _QUALIFIED_BACKENDS:
            return True, "qualified backend"
        return False, f"{name} is not a qualified backend; using compatibility rendering"

    @property
    def supports_reservation(self) -> bool:
        """Whether this backend is qualified for the reservation."""
        return self.capability()[0]

    def physical_size(self) -> Size:
        """Read the true viewport size from the backend.

        On Windows this is served natively by the outer output object; its inner VT output
        carries a zero-size stub and must never be asked.

        :return: the true terminal size
        """
        return self._output.get_size()

    def buffer_id(self) -> object:
        """Identify the screen buffer and viewport origin, where the backend exposes them.

        :return: an opaque identity comparable across generations, or ``None``
        """
        info_getter = getattr(self._output, "get_win32_screen_buffer_info", None)
        if info_getter is None:
            return None
        try:
            info = info_getter()
        except (OSError, AttributeError, NotImplementedError):  # pragma: no cover - diagnostic only
            return None
        return (info.srWindow.Left, info.srWindow.Top, info.dwSize.X, info.dwSize.Y)

    def show_drawn_part(self) -> None:
        """Have a classic Windows console show the part of its buffer it draws in.

        conhost keeps the rows which escape sequences address apart from those which its window
        shows. A resize can leave the first below the second, and the toolbar is then drawn where
        nobody can see it. Setting the cursor's position with the console's own call brings the two
        together, wherever the cursor is, so it is set to where it already is. Nothing changes in a
        console which has them together, nor in a terminal which has only one of them.
        """
        console = getattr(self._output, "win32_output", None)
        if console is None:
            return
        # What is still to be written can move the cursor
        self._output.flush()
        cursor = console.get_win32_screen_buffer_info().dwCursorPosition
        console.cursor_goto(row=cursor.Y, column=cursor.X)

    def cursor_row(self) -> int | None:
        """Read the cursor's physical row from a backend that can say without being asked.

        Windows serves the cursor from the console API, in the same call and in viewport
        coordinates, which is why its output never answers a cursor-position report. The VT
        backends have no such call and raise ``NotImplementedError``; there the row has to be
        requested from the terminal and arrives later, as a reply.

        Both reads come from the unwrapped backend, so the result is a *physical* row: the
        adapter's rows-below answer stops at the usable bottom, and would place the cursor
        one reservation too high.

        :return: the one-based physical row, or ``None`` where the backend cannot report it
        """
        try:
            rows_below = self._output.get_rows_below_cursor_position()
        except NotImplementedError:
            return None
        return self.physical_size().rows - rows_below + 1

    def cursor_column(self) -> int | None:
        """Read the cursor's column from a backend that can say without being asked, as with ``cursor_row()``.

        :return: the one-based column, or ``None`` where the backend cannot report it
        """
        screen_buffer_info = getattr(self._output, "get_win32_screen_buffer_info", None)
        if screen_buffer_info is None:
            return None
        return int(screen_buffer_info().dwCursorPosition.X) + 1

    def measure(self, generation: int, reserved_rows: int) -> Geometry:
        """Take a fresh geometry snapshot.

        Sampling happens at every activation and reconfiguration. Geometry frozen at
        construction is wrong the moment the window is resized.

        :param generation: the generation number to stamp on the snapshot
        :param reserved_rows: rows to withhold at the bottom
        :return: the snapshot
        """
        size = self.physical_size()
        return Geometry(
            generation=generation,
            physical_rows=size.rows,
            columns=size.columns,
            columns_before_wrapping=columns_before_wrapping(self._output),
            reserved_rows=reserved_rows,
            buffer_id=self.buffer_id(),
        )

    def write_margin_change(self, sequence: str) -> None:
        """Emit a margin change without moving the cursor.

        DECSTBM homes the cursor on set *and* on reset, so an unwrapped margin change drops
        rendering at the top of the screen and overwrites what is already there.

        :param sequence: the margin sequence to emit
        """
        self.cursor_was_moved = True
        self.command_has_margins = False
        self._output.write_raw(f"{cursor_save_sequence()}{sequence}{cursor_restore_sequence()}")
        # write_raw only appends to the backend's own buffer; the terminal has to see this
        # now rather than whenever something else happens to flush.
        self._output.flush()

    def make_room_below_cursor(self, rows: int) -> None:
        """Keep the cursor and preceding output above the band before narrowing margins.

        Full-screen margins must still be installed. Indexing down by the band's height
        scrolls only when the cursor is near the bottom. Moving back up by the same amount
        then leaves it at its original row, or at the last usable row if scrolling occurred.
        IND preserves the column and is independent of the tty's newline translation.

        This needs no CPR, so it also works before the application's input reader starts.
        The cursor saved by the margin change must be this adjusted position, not the old
        physical row which may now belong to the band. Flush the adjustment before the
        margin operation, so a failure there cannot strand it in the backend's buffer.

        :param rows: how many rows are to be free below the one the cursor is on
        """
        self._output.write_raw("\x1bD" * rows + f"\x1b[{rows}A")
        self._output.flush()

    def erase_below_cursor(self, *, cursor_row_is_fresh: bool = False) -> None:
        """Clear every row below the one the cursor is on, preserving the cursor.

        Used to wipe the old toolbar after a resize. Where its rows are by then depends on the
        terminal: one which adds rows at the bottom leaves them where they were, one which
        brings rows back from its scrollback moves them down with everything else, and one
        which rewraps a narrower window can turn each into two. In every case they are still
        below the row the cursor is on, which the rows of the old band always were.

        Unless output has moved on to them. A terminal sets its scroll region back to the
        whole screen when it is resized, and the next line of output to end then leaves the
        cursor at the start of the old band's first row instead of scrolling the region. A row
        which output has only just moved on to holds nothing of that output's, so it is
        cleared with the rows below it.

        The cursor must not be on the last row, where moving down would not move it and the
        erase would take the row it is on. Making room for the new band sees to that.

        :param cursor_row_is_fresh: whether the cursor is at the start of a row which command
            output has just moved on to, and has written nothing on
        """
        # A fresh row is erased from its second column, with the first cleared separately: iTerm2 saves
        # a screen which is erased from its top-left corner to its scrollback, band and all.
        erase = "\x1b[K\x1b[C\x1b[J" if cursor_row_is_fresh else "\x1b[B\r\x1b[J"
        # A terminal erases in the background color it was last told, which can be one that a command
        # has left on. Restoring the cursor brings the command's colors back with it.
        self._output.write_raw(f"{cursor_save_sequence()}\x1b[0m{erase}{cursor_restore_sequence()}")
        self._output.flush()

    def install_region(self, geometry: Geometry) -> None:
        """Install the scroll region described by ``geometry``.

        :param geometry: the snapshot to install margins for
        :raises ValueError: if the geometry is not eligible for a reservation
        """
        self.write_margin_change(scroll_region_sequence(geometry.physical_rows, geometry.reserved_rows))

    def release_region(self, geometry: Geometry | None = None) -> None:
        """Restore full-screen margins, removing owned toolbar cells before they can scroll.

        :param geometry: the region being released, if one was successfully installed
        """
        sequence = reset_scroll_region_sequence()
        if geometry is not None:
            # A resize or viewport move can invalidate the owned band before teardown.
            # If measurement fails, still reset the margins; do not guess where to erase.
            with suppress(Exception):
                if self.measure(geometry.generation, geometry.reserved_rows) == geometry:
                    # ED deliberately reaches the physical bottom here: these are the rows
                    # being returned, not application output. The save/restore below also
                    # preserves the prompt's cursor and attributes around the erase.
                    sequence = f"\x1b[{geometry.usable_rows + 1};1H\x1b[0m\x1b[J" + sequence
        self.write_margin_change(sequence)


class TerminalDisplay:
    """Owns the reservation for the lifetime of one command loop.

    Acquisition is re-entrant: nested leases share one reservation and only the outermost
    release tears it down. Release is idempotent, runs on the exception path, and always
    restores full-screen margins -- leaving them installed would make every later line of
    shell output scroll inside a region the shell knows nothing about.
    """

    def __init__(self, output: "Output", reserved_rows: int = 1) -> None:
        """Prepare a display over the given backend.

        :param output: the original, unwrapped output object
        :param reserved_rows: rows to withhold at the bottom of the screen
        :raises ValueError: if fewer than one row is reserved
        """
        if reserved_rows < 1:
            raise ValueError(f"reserved_rows must be at least 1, got {reserved_rows}")
        self._terminal = PhysicalTerminal(output)
        self._reserved_rows = reserved_rows
        self._generation = 0
        self._geometry: Geometry | None = None
        self._depth = 0
        self._adapter: ReservedOutput | None = None
        self._handoff_active = False
        self._deferred_band: Geometry | None = None
        #: The region which was to be torn down, until the terminal has been told so
        self._unreleased: Geometry | None = None
        #: Whether the terminal may have lost the toolbar although nothing here has changed. The
        #: next paint is a full one then.
        self.band_may_be_lost = False

    @property
    def terminal(self) -> PhysicalTerminal:
        """The unwrapped physical terminal."""
        return self._terminal

    @property
    def geometry(self) -> Geometry | None:
        """The current geometry snapshot, or ``None`` while released."""
        return self._geometry

    @property
    def is_reserved(self) -> bool:
        """Whether a reservation is currently installed."""
        return self._geometry is not None

    @property
    def handoff_active(self) -> bool:
        """Whether another terminal owner holds the screen, even below the height floor."""
        return self._handoff_active

    @property
    def output(self) -> "Output":
        """The output callers should render through: the adapter while reserved, else the backend."""
        if self._adapter is not None and self._geometry is not None:
            return self._adapter
        return self._terminal.output

    @property
    def lease_depth(self) -> int:
        """How many nested leases are currently held."""
        return self._depth

    def _measure(self) -> Geometry:
        """Take the next geometry snapshot, advancing the generation.

        :return: the new snapshot
        """
        self._generation += 1
        self._terminal.show_drawn_part()
        return self._terminal.measure(self._generation, self._reserved_rows)

    def acquire(self) -> bool:
        """Install the reservation, or take a nested lease on one already installed.

        A terminal too short for the floor is not an error and not a degraded mode: the lease
        is granted, no region is installed, and callers see full geometry through the
        original backend until the terminal grows.

        :return: whether a reservation is installed after this call
        """
        self._depth += 1
        if self._depth > 1:
            return self.is_reserved
        if not self._terminal.supports_reservation:
            return False

        try:
            geometry = self._measure()
            if not geometry.is_eligible:
                return False
            self._terminal.make_room_below_cursor(geometry.reserved_rows)
            self._terminal.install_region(geometry)
        except BaseException:
            # Give the lease back *first*. Cleanup can fail too -- a terminal that could not
            # be measured or written to may well refuse the reset as well -- and a lease
            # stranded by that failure makes every later acquire() a no-op at depth two,
            # which never retries the installation and never reports why.
            self._depth -= 1
            # Never leave margins half-installed; a failed acquisition falls back to ordinary
            # full-screen rendering rather than to an unknown terminal state. If even that
            # write fails there is nothing further to try, and the original error is the one
            # worth propagating.
            with suppress(Exception):
                self._terminal.release_region()
            raise

        self._geometry = geometry
        self._adapter = ReservedOutput(self._terminal.output, self)
        return True

    def release(self) -> None:
        """Drop one lease, tearing the reservation down when the last one goes.

        Calling this while already released does nothing, so cleanup paths may call it freely.
        """
        if self._depth == 0:
            return
        self._depth -= 1
        if self._depth > 0:
            return
        self._teardown()

    def _teardown(self) -> None:
        """Restore full-screen margins and drop the adapter."""
        self.clear_deferred_band()
        self._adapter = None
        self._handoff_active = False
        if self._geometry is None:
            return
        self._unreleased, self._geometry = self._geometry, None
        self.finish_release()

    def finish_release(self) -> None:
        """Give the rows back if the terminal did not take that when the last lease went.

        A write can fail and a later one succeed. The scroll region would stay after the application
        then, for the shell to find.
        """
        if self._unreleased is not None:
            self._terminal.release_region(self._unreleased)
            self._unreleased = None

    def reconfigure(self, *, cursor_row_is_fresh: bool = False) -> bool:
        """Resample the terminal and re-establish the reservation for the new geometry.

        Used after a resize, and on the way back from a handoff. A terminal that has shrunk
        below the floor releases rather than narrowing, and one that has grown back above it
        reacquires. An unqualified backend never installs anything: a refused acquisition
        still holds a lease, so capability is re-checked here rather than assumed settled.

        :param cursor_row_is_fresh: whether the cursor is at the start of a row which command
            output has just moved on to, so that the row holds none of it
        :return: whether a reservation is installed after this call
        """
        if self._depth == 0:
            return False
        if self._handoff_active:
            # A handoff keeps the lease deliberately, so lease depth alone does not mean the
            # terminal is ours. Reinstalling margins here would restrict the screen of the
            # program currently owning it. The resize is not lost: the return path measures
            # afresh rather than restoring whatever was installed before the handoff.
            return False
        previous = self._geometry
        geometry = self._measure()
        if not geometry.is_eligible or not self._terminal.supports_reservation:
            if self._geometry is not None:
                # First, so that it is attempted again if the terminal does not take it
                self._terminal.release_region()
                self._geometry = None
                self._adapter = None
                # What is left of the toolbar would stay, and output be written over it. It is
                # below the cursor's row, as it is after any other resize: see below.
                self._terminal.make_room_below_cursor(1)
                self._terminal.erase_below_cursor(cursor_row_is_fresh=cursor_row_is_fresh)
            return False
        if previous is None:
            # The guest may have scrolled to the physical bottom, just as the shell
            # that launched us may have done before the initial acquisition.
            self._terminal.make_room_below_cursor(geometry.reserved_rows)
        elif geometry.physical_size != previous.physical_size:
            self._clear_old_band(geometry.reserved_rows, cursor_row_is_fresh=cursor_row_is_fresh)
        self._terminal.install_region(geometry)
        self._geometry = geometry
        if self._adapter is None:
            self._adapter = ReservedOutput(self._terminal.output, self)
        return True

    def _clear_old_band(self, reserved_rows: int, *, cursor_row_is_fresh: bool = False) -> None:
        """Have the rows of a resized terminal ready for the band, without what is left of the old one.

        :param reserved_rows: how many rows the band is to have
        :param cursor_row_is_fresh: as for :meth:`reconfigure`
        """
        # The terminal may have reset its margins or kept the old ones; either way the old
        # region no longer describes the screen, so start from full-screen margins -- which is
        # also what making room needs, so that an index at the bottom scrolls the whole screen
        # rather than an obsolete region.
        self._terminal.release_region()
        # A terminal that shrank may have left the cursor, and the output on its row, in the
        # rows the new band will take. Making room scrolls that output up into the usable
        # region and moves the cursor with it, column intact, before the band is installed over
        # those rows and painted.
        self._terminal.make_room_below_cursor(reserved_rows)
        # The old band's text is still on the screen, and not necessarily on the rows it was
        # painted on: see erase_below_cursor(). It is below the cursor's row wherever the
        # terminal has put it, and so is nothing else: output goes on from the cursor, and a
        # prompt redraws itself after a resize.
        self._terminal.erase_below_cursor(cursor_row_is_fresh=cursor_row_is_fresh)

    def clear_band_for_output(self, *, cursor_row_is_fresh: bool = False) -> None:
        """Give a write the whole screen, on a terminal which may have a size it has not told of.

        No region fits then. Output would run on to the toolbar past the end of one which is too long, and
        stop scrolling below the end of one which is too short. :meth:`renew_region` ends this, and is to
        be called as soon as the output is written.

        :param cursor_row_is_fresh: as for :meth:`reconfigure`. The band can be on that row: Windows Terminal
            can move everything up as its window gets shorter, but for the cursor.
        """
        if self._geometry is None:
            return
        self.band_may_be_lost = True
        self._terminal.show_drawn_part()
        self._clear_old_band(self._geometry.reserved_rows, cursor_row_is_fresh=cursor_row_is_fresh)

    def renew_region(self) -> None:
        """Install the region again as it is, for a terminal which may have lost it.

        Nothing changes in one which has not: the cursor is above the band, and making room for
        that moves it down into the band and back. Nor in one where a command has set a region of
        its own, which is that command's to keep for as long as it runs.
        """
        if self._geometry is None or self._terminal.command_has_margins:
            return
        self._terminal.show_drawn_part()
        self._terminal.release_region()
        self._terminal.make_room_below_cursor(self._geometry.reserved_rows)
        self._terminal.install_region(self._geometry)

    def release_region_for_handoff(self, *, defer_band_clear: bool = False) -> None:
        """Restore full-screen margins for a program taking the terminal over.

        The reservation is remembered rather than dropped: the lease is still held, and
        :meth:`reacquire_region_after_handoff` puts the region back afterwards. The two screen
        buffers keep separate margin state and the program taking over knows nothing about a
        reservation, so the main buffer is left as the shell expects it.

        Ownership is recorded whether or not a region happened to be installed. A terminal
        that had shrunk below the floor is released but still ours, and a guest can take it
        from that state just as readily; tying the record to the geometry snapshot would let
        a later resize reinstall margins over the guest's screen.

        :param defer_band_clear: retain the bar while a managed pager prepares its first
            frame. The bridge clears it before commit; recovery and teardown clear it too.
        """
        if self._depth == 0:
            return
        self._handoff_active = True
        if self._geometry is None:
            return
        geometry, self._geometry = self._geometry, None
        if defer_band_clear:
            # A managed pager can prepare its full-screen frame while the old bar remains
            # visible. Clear it only when that frame is ready to replace the main screen.
            self._deferred_band = geometry
            self._terminal.release_region()
        else:
            self._terminal.release_region(geometry)

    def clear_deferred_band(self) -> None:
        """Clear a pager's retained main-screen bar before emission, recovery, or shutdown."""
        geometry, self._deferred_band = self._deferred_band, None
        if geometry is not None:
            self._terminal.release_region(geometry)

    def reacquire_region_after_handoff(self) -> None:
        """Re-establish the reservation after a program hands the terminal back.

        Geometry is measured afresh rather than restored from whatever was installed before
        the handoff: the program in between may have resized the window, and a region
        installed from a stale height puts the toolbar somewhere other than the bottom row.
        """
        if not self._handoff_active or self._depth == 0:
            return
        self.clear_deferred_band()
        self._handoff_active = False
        # Coming back is an ordinary reconfiguration, so it goes through the one path that
        # does the whole job: re-check backend capability, measure, install only if the
        # result is eligible, and rebind the adapter. Reinstalling margins here directly
        # would leave a reserved terminal whose callers still hold the plain backend, and
        # therefore unbounded erases running over the reserved row.
        self.reconfigure()

    def revalidate_viewport(self) -> bool:
        """Re-check the viewport origin and rebuild the region if it moved.

        A moved viewport makes absolute row numbers address different cells even when width
        and height have not changed, so it invalidates the generation on its own.

        :return: whether a reservation is installed after this call
        """
        if self._geometry is None:
            return False
        if self._terminal.buffer_id() == self._geometry.buffer_id:
            return True
        return self.reconfigure()

    def __enter__(self) -> Self:
        """Acquire a lease."""
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release the lease, including when the body raised."""
        self.release()
