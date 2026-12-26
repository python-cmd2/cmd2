"""Write command output to a reserved terminal, in order and on the record.

In legacy rendering, output written while a command runs goes through prompt-toolkit's stdout
proxy, which erases the toolbar, prints, and draws it again. That erase-and-redraw is the
flicker the reserved row exists to remove: with rows withheld from scrolling, output can go
straight to the terminal and the toolbar simply stays where it is.

Straight to the terminal, but not at any moment. Two rules make that safe.

**One writer at a time.** The write and its flush happen inside the terminal transaction, the
same one the painter and the renderer take, so a command's output and a toolbar paint reach
the terminal one after the other rather than interleaved.

**The bridge learns inside that transaction.** Output moves the cursor and may scroll the
screen, which invalidates what the renderer believes about the prompt. Telling the bridge
after the lock is released would tell it about a terminal that may have changed again in
between; telling it inside is what makes "the terminal changed" and "the change was recorded"
one event.

No prompt origin is claimed. Where the cursor ended up after arbitrary output -- wrapped
lines, embedded control sequences, a resize mid-write -- is not something this layer knows, and
a guess would put the next prompt over committed output. Recovery asks the terminal instead.
"""

from collections import deque
from itertools import groupby
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from .terminal_transaction import TerminalLock

if TYPE_CHECKING:  # pragma: no cover
    from typing import TextIO

    from prompt_toolkit.output import Output

#: The most characters which are held while the pager is open. Past this, the oldest are let go.
_MAX_HELD_CHARACTERS = 1_000_000


class OutputHold:
    """Keep output back while the pager has the screen, and write it once the pager is closed.

    Another thread can print while the pager is open. Written then, its output would go over the
    page, on a screen whose contents are thrown away when the pager closes. It is kept instead,
    and the thread does not have to wait. Everything here happens inside the terminal transaction,
    so no write can fall between the last of the output which was held and the first which is not.

    A thread which goes on writing while a pager is left open would have what is held grow without
    end. Only the newest writes are kept, as a terminal keeps only the newest lines of its
    scrollback, and a line which says how much was let go is written before them.
    """

    def __init__(self, lock: TerminalLock, limit: int = _MAX_HELD_CHARACTERS) -> None:
        """Hold nothing yet.

        :param lock: the terminal transaction lock which the writers share
        :param limit: the most characters to hold. The newest write is always held, however long.
        """
        self._lock = lock
        self._limit = limit
        self._held: deque[tuple[SerializedTerminalWriter, str]] | None = None
        self._size = 0
        self._dropped = 0

    def start(self) -> None:
        """Keep what is written from now on."""
        with self._lock.transaction("hold output"):
            if self._held is None:
                self._held = deque()
                self._size = 0
                self._dropped = 0

    def keep(self, writer: "SerializedTerminalWriter", data: str) -> bool:
        """Keep output back if that is what is being done, inside the writer's own transaction.

        :param writer: what the output is to be written with
        :param data: the text to keep
        :return: whether it was kept, and is not to be written now
        """
        if self._held is None:
            return False
        self._held.append((writer, data))
        self._size += len(data)
        while self._size > self._limit and len(self._held) > 1:
            _, oldest = self._held.popleft()
            self._size -= len(oldest)
            self._dropped += len(oldest)
        return True

    def release(self) -> None:
        """Write what was kept, in the order it came, and keep nothing more.

        Safe to call when nothing is being held: each of the ways in which a pager can come to its
        end reaches this.
        """
        with self._lock.transaction("write held output"):
            held, self._held = self._held, None
            dropped, self._dropped = self._dropped, 0
            self._size = 0
            if held and dropped:
                held[0][0].write(f"[{dropped:,} characters of output were dropped while the pager was open]\n")
            for writer, pieces in groupby(held or (), key=itemgetter(0)):
                writer.write("".join(data for _, data in pieces))


class SerializedTerminalWriter:
    """A stream that writes to the terminal under the terminal transaction lock."""

    def __init__(
        self,
        stream: "TextIO",
        lock: TerminalLock,
        bridge: Any = None,
        *,
        output: "Output | None" = None,
        hold: OutputHold | None = None,
    ) -> None:
        """Wrap the terminal's own stream.

        :param stream: the *original* terminal stream. Never a proxy over it: a physical
            writer that routed back into a proxy would queue its own output behind itself.
        :param lock: the terminal transaction lock every cmd2-controlled writer shares
        :param bridge: the renderer bridge to inform of managed output, if one is active
        :param output: the qualified physical backend, when writing to a reserved terminal.
            Its outer flush owns platform setup such as Windows VT console mode.
        :param hold: what keeps the output back while the pager has the screen
        """
        self._stream = stream
        self._lock = lock
        self.bridge = bridge
        self._output = output
        self._hold = hold
        # prompt-toolkit's Windows backend sets the console mode around every flush, and the
        # mode it sets does not wrap at the end of a row: what is written past the last column
        # is written over it. Upstream's stdout proxy turns autowrap on before each write for
        # that reason, and this writer takes that proxy's place. That backend is the one which
        # holds a VT writer of its own; any other is sent exactly what it was given.
        self._flush_resets_autowrap = hasattr(output, "vt100_output")

    @property
    def stream(self) -> "TextIO":
        """The terminal stream being written to."""
        return self._stream

    def write(self, data: str) -> int:
        """Write command output to the terminal, then record that it happened.

        :param data: the text to write
        :return: the number of characters written, or kept to be written once the pager is closed
        :raises TypeError: if it is not text
        """
        if not isinstance(data, str):
            # As a text stream does. The backend would put it in its buffer, where it would make
            # that flush and each one after it fail.
            raise TypeError(f"write() argument must be str, not {type(data).__name__}")
        with self._lock.transaction("managed write"):
            if self._hold is not None and self._hold.keep(self, data):
                return len(data)
            try:
                before_write = getattr(self.bridge, "before_managed_write", None)
                if before_write is not None:
                    before_write(data)
                if self._output is None:
                    written = self._stream.write(data)
                else:
                    if self._flush_resets_autowrap:
                        self._output.enable_autowrap()
                    self._output.write_raw(data)
                    written = len(data)
                # Flushed before the lock is given up. Left buffered, this output would reach
                # the terminal after whatever paints next, which is the ordering the
                # transaction is supposed to establish.
                self.flush()
            finally:
                # Recorded whether or not the write succeeded, and still inside the
                # transaction. The bridge drops any frame prepared against the cursor this
                # output moved and bumps its generation so one preparing concurrently cannot
                # commit against the terminal as it was. It does not erase or repaint: command
                # output goes below an empty command display, so a line in progress -- one that
                # did not end in a newline -- stays on screen for the next write to continue.
                if self.bridge is not None:
                    self.bridge.note_managed_write(data=data)
        return written

    def flush(self) -> None:
        """Flush the terminal stream.

        Nothing is recorded: a flush moves no cursor and scrolls nothing, so it invalidates
        nothing either. The write that produced the buffered output already said so.
        """
        with self._lock.transaction("managed flush"):
            if self._output is None:
                self._stream.flush()
            else:
                self._output.flush()

    def __getattr__(self, name: str) -> Any:
        """Delegate file attributes to the terminal stream.

        :param name: the attribute to fetch
        :return: the underlying stream's attribute
        """
        return getattr(self._stream, name)
