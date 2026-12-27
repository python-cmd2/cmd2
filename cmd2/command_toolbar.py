"""Internal support for displaying a toolbar during synchronous commands."""

import asyncio
import codecs
import contextlib
import contextvars
import functools
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Generator
from types import FrameType
from typing import TYPE_CHECKING, Any, TextIO, TypeVar, cast

from prompt_toolkit.application import Application, create_app_session, run_in_terminal
from prompt_toolkit.application.current import _current_app_session, get_app_session
from prompt_toolkit.cache import SimpleCache
from prompt_toolkit.data_structures import Size
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition, to_filter
from prompt_toolkit.input.typeahead import get_typeahead, store_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.containers import ConditionalContainer
from prompt_toolkit.output import Output
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.patch_stdout import StdoutProxy
from prompt_toolkit.renderer import Renderer
from prompt_toolkit.utils import get_cwidth, suspend_to_background_supported

from .pager import Pager, output_fits, text_columns, writable
from .toolbar.managed_output import OutputHold, SerializedTerminalWriter
from .toolbar.reserved_output import ReservedOutput

if TYPE_CHECKING:
    from .cmd2 import Cmd
    from .toolbar.prompt_toolkit_bridge import PromptToolkitBridge

#: How long to wait for the display to report that it has started. Long enough that a busy
#: machine is not mistaken for a broken one, short enough that a command is never held forever.
_STARTUP_TIMEOUT = 10.0

#: How long to wait for the display's thread to finish. Bounded for the same reason: a render
#: callback blocked inside it would otherwise hold whoever is tearing the display down.
_SHUTDOWN_TIMEOUT = 10.0

#: How soon after one redraw the next can follow while a command runs, however much it writes. No eye can follow more.
_SHORTEST_REFRESH = 0.02

#: What part of its time a command may lose to a toolbar which is drawn again because of what the command writes
_TOOLBAR_SHARE = 0.1

#: How long a slow toolbar waits at the most. One which is slow only once, as when it is first asked for, is soon back.
_LONGEST_REFRESH = 1.0

#: How long a pager waits for the terminal to say where its cursor is, which is as long as prompt-toolkit does
_CURSOR_REPORT_TIMEOUT = 1.0

# Control sequences, operating system commands, and two-character escapes: text which takes
# no room on the screen.
_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")

# Erases what "erase down" does when the cursor is in the first column of a row, without
# erasing from the top-left corner of the screen: the row itself, then from its second column
# to the end of the screen, and back.
ERASE_DOWN_FROM_FIRST_COLUMN = "\x1b[K\x1b[C\x1b[J\x1b[D"

_F = TypeVar("_F", bound=Callable[..., Any])
_R = TypeVar("_R")


def suspend_process_group(suspend_group: bool = True) -> None:
    """Stop this process, or its whole process group, with SIGTSTP from any thread.

    A process-directed stop signal can be taken by a thread other than the sender. Sent
    from the display thread, it lands on the main thread, and the display thread carries
    on for a few milliseconds: it puts the terminal back into raw mode and redraws before
    the job has stopped. When the shell resumes the job it restores the modes it saved
    beforehand, and nothing is left to undo that -- the terminal stays cooked, keys are
    held until Enter, and every cursor-position query is echoed as ``^[[row;colR``.

    So after sending the signal this thread waits for the stop to take it too. A stop
    shows as time passing while asleep; a signal that was ignored, or discarded for an
    orphaned process group, shows as nothing, and the wait ends on its own.

    :param suspend_group: stop the whole process group, as a shell's Ctrl-Z would, rather
        than only this process
    """
    if not hasattr(signal, "SIGTSTP"):  # pragma: no cover - POSIX only
        return
    os.kill(0 if suspend_group else os.getpid(), signal.SIGTSTP)
    deadline = time.monotonic() + 0.25
    while (before := time.monotonic()) < deadline:
        time.sleep(0.01)
        if time.monotonic() - before > 0.1:
            return


def suspend_toolbar(func: _F) -> _F:
    """Give a method exclusive access to the terminal, reserved rows included.

    For methods that hand the terminal to something else: a shell command, an editor, an
    embedded interpreter, an external pager. Anything that does not know about a scroll region
    must not be given one.
    """

    @functools.wraps(func)
    def wrapped(self: "Cmd", *args: Any, **kwargs: Any) -> Any:
        with self.suspend_bottom_toolbar():
            return func(self, *args, **kwargs)

    return cast(_F, wrapped)


def quiesce_toolbar(func: _F) -> _F:
    """Stop the command display for a method without giving the terminal away.

    For methods that need the renderer and the input reader quiet but are still part of the
    command loop -- command finalization above all, which restores terminal input settings at
    the end of every command and must leave the toolbar exactly where it was.
    """

    @functools.wraps(func)
    def wrapped(self: "Cmd", *args: Any, **kwargs: Any) -> Any:
        with self._quiesce_bottom_toolbar():
            return func(self, *args, **kwargs)

    return cast(_F, wrapped)


def _on_own_screen(renderer: Renderer) -> bool:
    """Return whether a renderer has the terminal's alternate screen, which it gives up while it lends the terminal."""
    return bool(getattr(renderer, "_in_alternate_screen", False))


def _terminal_output(renderer: Renderer) -> Output:
    """Return the output which writes to the terminal what a renderer draws.

    With reserved rendering that is the one behind the adapter, which passes an erase or a write straight to it while
    nothing is reserved, and nothing is while the pager is open. A recorded frame is replayed onto the same one.
    """
    output = renderer.output
    return output.wrapped if isinstance(output, ReservedOutput) else output


@contextlib.contextmanager
def erasing_from_the_second_column(renderer: Renderer) -> Generator[None]:
    """Have a terminal erase its screen without iTerm2 keeping what was on it.

    iTerm2 saves a screen which is erased from its top-left corner to its scrollback, as a
    shell's ``clear`` expects, and the alternate screen is no exception. A renderer erases its
    screen from there when it is reset, which a full-screen one is when it closes, when the
    terminal is resized and when it lends the terminal. Each would leave a page in the
    scrollback of the screen the pager was started from.

    The renderer always erases from the first column of a row, which is what lets the same
    cells be erased starting from the second. It goes up to the first row by as many rows as it
    put the cursor below it. That is too few in xterm, which moves everything down to bring rows
    back from its scrollback when it becomes taller. So on a screen of its own it is sent to the
    corner, where it means to be.

    Only an output which writes escape sequences itself is changed, and it is put back afterwards.

    :param renderer: what draws the pager
    """
    output = _terminal_output(renderer)
    if not isinstance(output, Vt100_Output):
        yield
        return

    def erase_down() -> None:
        corner = "\x1b[H" if _on_own_screen(renderer) else ""
        output.write_raw(corner + ERASE_DOWN_FROM_FIRST_COLUMN)

    with _replacing(output, "erase_down", erase_down):
        yield


@contextlib.contextmanager
def moving_down_without_line_breaks(renderer: Renderer) -> Generator[None]:
    """Have a renderer move down a screen of its own without ever scrolling it.

    A renderer moves down by writing line breaks, which scroll the screen if it is on the last
    row. A full-screen one only does that if the terminal has become shorter since the frame was
    begun, as it does over and over while a window is dragged smaller. iTerm2 then saves what
    scrolls off the top to its scrollback, so each such frame would leave the top of a page
    there. Moving the cursor down stops at the last row, and the frame drawn for the new size
    replaces this one.

    Only an output which writes escape sequences itself is changed, and it is put back afterwards.

    :param renderer: what draws the pager
    """
    output = _terminal_output(renderer)
    if not isinstance(output, Vt100_Output):
        yield
        return
    write = output.write

    def write_or_move_down(data: str) -> None:
        rows = data.count("\r\n")
        if rows and len(data) == 2 * rows and _on_own_screen(renderer):
            output.write_raw(f"\r\x1b[{rows}B")
        else:
            write(data)

    with _replacing(output, "write", write_or_move_down):
        yield


@contextlib.contextmanager
def _replacing(output: Output, name: str, method: Callable[..., None]) -> Generator[None]:
    """Replace a method of one output, and put back whatever it had before, which may be an earlier replacement."""
    own = vars(output)
    earlier = own.get(name)
    own[name] = method
    try:
        yield
    finally:
        if earlier is None:
            own.pop(name, None)
        else:
            own[name] = earlier


def is_legacy_console(output: Output) -> bool:
    """Return whether an output is a legacy Windows console, which shows an escape sequence as text.

    It gets prompt-toolkit's Win32Output which, unlike its other Windows outputs, has no vt100
    output to write escape sequences with.

    :param output: the output of a prompt-toolkit application
    """
    return hasattr(output, "get_win32_screen_buffer_info") and not hasattr(output, "vt100_output")


def writes_above_toolbar(stream: object) -> bool:
    """Return whether what is written to a stream goes above a displayed toolbar."""
    return isinstance(stream, ToolbarStream) and (stream.proxy is not None or stream.serializer is not None)


def pipe_target(stream: Any) -> Any:
    """Return the stream a pipe process can inherit, or ``None`` if its output must be captured.

    A pipe process may be interactive, such as ``less`` or ``fzf``, so it needs the real
    terminal rather than a stream this process reads on its behalf. Look through a
    :class:`ToolbarStream` wrapper, but only hand back a stream owning a file descriptor.
    """
    if isinstance(stream, ToolbarStream):
        stream = stream.original
    try:
        stream.fileno()
    except (AttributeError, OSError):
        # io.UnsupportedOperation, raised by streams like io.StringIO, subclasses OSError.
        return None
    return stream


def _redraw_interval(spent: float, refresh_interval: float | None, own_interval: float | None) -> float:
    """Return how soon after one redraw the next can follow while a command runs.

    :param spent: how long the last redraw took, most of which is the application's get_bottom_toolbar()
    :param refresh_interval: how often the application has the toolbar drawn again, which is not made longer
    :param own_interval: the shortest time between two redraws which the application has set, if any
    """
    longest = min(refresh_interval or _LONGEST_REFRESH, _LONGEST_REFRESH)
    return max(min(spent / _TOOLBAR_SHARE, longest), _SHORTEST_REFRESH, own_interval or 0.0)


class _DisplayStillRunningError(RuntimeError):
    """Raised when the display's thread did not finish within its timeout.

    Nothing was relinquished: the thread is still inside the application, so whatever was
    about to be done with the terminal must not be.
    """


# Set while output is written above the toolbar, for which the display keeps the terminal raw.
_writing_above_toolbar: contextvars.ContextVar[bool] = contextvars.ContextVar("_writing_above_toolbar", default=False)

# Marks a display's own thread, where its callbacks run, such as the bottom toolbar's. A context variable would not do:
# what another thread asks of the display's event loop runs in a copy of that thread's context.
_display_thread = threading.local()


def on_display_thread() -> bool:
    """Whether this is a display's own thread, which has to keep running for that display to start or to stop."""
    return getattr(_display_thread, "active", False)


class _ContextStdoutProxy(StdoutProxy):
    """Print above the toolbar from its isolated application session, keeping unfinished lines.

    prompt-toolkit draws the toolbar starting at the cursor, and erases it from the first
    column of that row before printing anything more. Output which stopped in the middle of
    a line, such as ``Working...`` or a progress line ending in a carriage return, would be
    erased with it. So a line left unfinished is ended on the screen, which gives the toolbar
    a row of its own, and it is continued from where it stopped when more output arrives.
    """

    def __init__(self, toolbar_rows: Callable[[], int] = lambda: 1, *, own_screen: bool = False) -> None:
        """Start printing above a toolbar.

        :param toolbar_rows: returns how many rows the toolbar takes below the output
        :param own_screen: True if the display draws on the alternate screen from its start to its stop, so that nothing
                           is drawn below the output
        """
        self._own_screen = own_screen
        # The line which output last left unfinished, exactly as written. Set before the
        # base class starts the thread which reads it.
        self._unfinished = ""
        self._toolbar_rows = toolbar_rows
        # The worker already combines queued writes. A batching sleep would also delay
        # close(), which runs at each command finalization boundary.
        super().__init__(raw=True, sleep_between_writes=0)

    def _start_write_thread(self) -> threading.Thread:
        context = contextvars.copy_context()
        thread = threading.Thread(target=context.run, args=(self._write_thread,), daemon=True)
        thread.start()
        return thread

    def _write_and_flush(self, loop: asyncio.AbstractEventLoop | None, text: str) -> None:
        """Write text above the toolbar as the base class does, continuing an unfinished line."""

        def write_and_flush() -> None:
            output = self._output
            # See the base class: Windows resets autowrap at each flush.
            output.enable_autowrap()
            if self._own_screen:
                # The terminal puts the cursor back where the last output left it as the display leaves the alternate
                # screen for this. That can be partway along a line written before the display started. The text goes on
                # from there, and nothing drawn would erase a line which it leaves unfinished.
                output.write_raw(text)
                output.flush()
                return
            if self._unfinished:
                # The cursor is at the start of the row below the unfinished line. Go back
                # to the row its last carriage return left it on, and write the rest of
                # it again to put the cursor, and any style it set, where they were.
                output.cursor_up(self._rows(self._unfinished))
                output.write_raw(self._unfinished)
            output.write_raw(text)
            line = self._last_line(self._unfinished + text)
            if line:
                output.write_raw("\r\n")
            # A line whose start has scrolled off the screen can't be found again, so it
            # stays ended where it is. Its first row scrolls off once the screen has no
            # room for the whole line and the toolbar below it. A row is needed below the
            # line even with no toolbar, for the cursor which ended it.
            room = output.get_size().rows - max(1, self._toolbar_rows())
            self._unfinished = line if self._rows(line) <= room else ""
            output.flush()

        if loop is None:
            write_and_flush()
        else:
            loop.call_soon_threadsafe(self._write_in_terminal, write_and_flush)

    @staticmethod
    def _write_in_terminal(write: Callable[[], None]) -> None:
        """Run write in the terminal as run_in_terminal() does, but with the terminal left raw while it writes."""
        # run_in_terminal() runs it in a task, which starts with a copy of this context.
        token = _writing_above_toolbar.set(True)
        try:
            run_in_terminal(write, in_executor=False)
        finally:
            _writing_above_toolbar.reset(token)

    @staticmethod
    def _last_line(text: str) -> str:
        """Return what must be written again to continue the line which text leaves unfinished.

        :param text: everything written since the last finished line
        :return: the unfinished line from its last carriage return, or "" if the last line is
            finished
        """
        line = text.rpartition("\n")[2]
        if not line.strip("\r"):
            # Nothing has been written on this row, wherever the cursor returned to.
            return ""
        # A carriage return went back to the start of the row the cursor is on, so nothing
        # before it is needed to find that place again. Dropping it also keeps a progress
        # line which is redrawn thousands of times from growing without bound.
        return line[max(0, line.rfind("\r")) :]

    def _rows(self, line: str) -> int:
        """Return how many rows below its start the cursor was left after line was ended."""
        width = self._width(line)
        columns = self._wrap_columns()
        if self._wraps_at_once():
            # A line which has just filled a row has put the cursor on the next one.
            return width // columns + 1
        return max(1, -(-width // columns))

    def _wraps_at_once(self) -> bool:
        """Return whether the terminal moves to the next row as soon as a row is full.

        A terminal which understands escape sequences waits for the next character. A legacy
        Windows console does not wait.
        """
        return is_legacy_console(self._output)

    def _wrap_columns(self) -> int:
        """Return how many columns the terminal fits on a row before it wraps a line.

        prompt-toolkit's Windows outputs report one column fewer than the console has, which
        keeps what prompt-toolkit draws out of the last column. Text written raw is wrapped by
        the console itself, at the width of its screen buffer.
        """
        screen_buffer_info = getattr(self._output, "get_win32_screen_buffer_info", None)
        if screen_buffer_info is not None:
            return max(1, int(screen_buffer_info().dwSize.X))
        return max(1, self._output.get_size().columns)

    @staticmethod
    def _width(line: str) -> int:
        return get_cwidth(_ESCAPE_RE.sub("", line))


class OtherSigintHandler:
    """Hold off a SIGINT handler other than cmd2's, which only cmdloop() installs, and tell it afterwards of a Ctrl-C.

    Python's own handler raises KeyboardInterrupt wherever the main thread is. Only the main thread uses this, as Python
    runs signal handlers there, and lets no other thread replace one.
    """

    def __init__(self, cmd: "Cmd") -> None:
        """Start with no handler held off."""
        self._cmd = cmd
        self._handler: Callable[[int, FrameType | None], Any] | None = None
        self._held: tuple[int, FrameType | None] | None = None

    def hold_off(self) -> None:
        """Replace the handler, unless it is cmd2's."""
        handler = signal.getsignal(signal.SIGINT)
        # What is not callable ignores the signal, or has it end the process.
        if callable(handler) and handler != self._cmd.sigint_handler:
            self._held = None
            signal.signal(signal.SIGINT, self._hold)
            self._handler = handler

    def _hold(self, signum: int, frame: FrameType | None) -> None:
        self._held = (signum, frame)

    def put_back(self) -> None:
        """Put back the handler which was replaced, and call it if a Ctrl-C has arrived since."""
        handler, self._handler = self._handler, None
        if handler is not None:
            signal.signal(signal.SIGINT, handler)
            if self._held is not None:
                handler(*self._held)


class SigintHold:
    """Hold a Ctrl-C back while the main thread does something short which an exception must not cut short.

    Unlike Cmd.sigint_protection, which ignores a Ctrl-C, this acts on it as the block ends.
    """

    def __init__(self, cmd: "Cmd") -> None:
        """Start with nothing held back."""
        # Only the main thread uses these, as Python runs signal handlers there.
        self._depth = 0
        self._held: Callable[[], None] | None = None
        self._other_handler = OtherSigintHandler(cmd)

    def hold(self, handle: Callable[[], None]) -> bool:
        """Keep what a signal handler has to do until the block ends.

        :param handle: called at the end of the block
        :return: False if the main thread is not in such a block, so the handler has to do it now
        """
        if not self._depth:
            return False
        self._held = handle
        return True

    def __enter__(self) -> None:
        """Begin to hold a Ctrl-C back, if this is the main thread."""
        if threading.current_thread() is threading.main_thread():
            if not self._depth:
                self._other_handler.hold_off()
            self._depth += 1

    def __exit__(self, *args: object) -> None:
        """Act on a Ctrl-C which was held back."""
        if threading.current_thread() is threading.main_thread():
            self._depth -= 1
            if not self._depth:
                # Taken first, as another Ctrl-C can raise from here on. It would be left for a later write to act on.
                handle, self._held = self._held, None
                self._other_handler.put_back()
                if handle is not None:
                    handle()


class ToolbarStream:
    """Keep a stable stream identity across suspensions and cmd2 redirections.

    Output has three possible destinations, in priority order. A *serializer* is installed in
    reserved mode: the toolbar sits in rows withheld from scrolling, so output goes straight
    to the terminal under the terminal transaction rather than through a proxy that erases the
    toolbar and draws it again. A *proxy* is prompt-toolkit's, used in legacy rendering to put
    output above a toolbar that does scroll. With neither, the terminal stream itself -- which
    is what a suspended toolbar leaves behind.
    """

    def __init__(self, original: TextIO, lock: "threading.RLock", sigint_hold: SigintHold) -> None:
        """Wrap a terminal stream while preserving its ordinary file attributes."""
        self.original = original
        self.proxy: StdoutProxy | None = None
        self.serializer: SerializedTerminalWriter | None = None
        # Whether the display has stopped, and this is of no more use
        self.stopped = False
        # Shared with the toolbar so a write from another thread cannot land on a proxy
        # that is being closed. Such a write is accepted by the dead proxy and discarded.
        self._lock = lock
        # The proxy puts text in a queue.Queue. An exception raised within its put() can leave the lock of the queue
        # held, and a signal handler which writes while put() has it waits for it. No more could be written after either.
        # A serialized write has the lock of the terminal, which the display's thread also waits for, and an exception can
        # leave that held as well. It keeps count of where the cursor is, too, which a write cut short would make wrong.
        # A write to the terminal itself can wait for the terminal, so a Ctrl-C must be able to end that.
        self._sigint_hold = sigint_hold
        self.buffer = _ToolbarBuffer(self)

    def write(self, data: str) -> int:
        """Write above the toolbar, or directly while the toolbar is suspended."""
        with self._lock:
            serializer = self.serializer
            if serializer is None:
                if self.proxy is None:
                    return self.original.write(data)
                with self._sigint_hold:
                    return self.proxy.write(data)
        # Chosen and performed in one acquisition, or performed after a single one. Deciding
        # under the lock, releasing it, and then taking it again to act would let the
        # destination change in between -- a serializer installed in that gap would be
        # skipped, and its write would reach the terminal outside any transaction.
        #
        # The serializer runs after the release because it takes the terminal lock, which is
        # the last lock in the output path: carrying a routing lock into it is the deadlock
        # the ordering rule exists to prevent.
        with self._sigint_hold:
            return serializer.write(data)

    def flush(self) -> None:
        """Flush the currently active output stream."""
        with self._lock:
            serializer = self.serializer
            if serializer is None:
                if self.proxy is None:
                    self.original.flush()
                else:
                    with self._sigint_hold:
                        self.proxy.flush()
                return
        with self._sigint_hold:
            serializer.flush()

    def __getattr__(self, name: str) -> Any:
        """Delegate file attributes to the original terminal stream."""
        return getattr(self.original, name)


def without_stopped_display(stream: Any) -> Any:
    """Return the stream which a display that has stopped wrapped, or the stream itself if no such display did."""
    while isinstance(stream, ToolbarStream) and stream.stopped:
        stream = stream.original
    return stream


class _ToolbarBuffer:
    """Decode subprocess output incrementally, including split Unicode characters."""

    def __init__(self, stream: ToolbarStream) -> None:
        self.stream = stream
        self._decoder = codecs.getincrementaldecoder(stream.original.encoding or "utf-8")(errors="replace")
        self._lock = threading.Lock()

    def write(self, data: bytes) -> int:
        with self._lock:
            self.stream.write(self._decoder.decode(data))
        return len(data)

    def flush(self) -> None:
        self.stream.flush()

    def finish(self) -> None:
        with self._lock:
            self.stream.write(self._decoder.decode(b"", final=True))
            self._decoder.reset()


class _NotRunningError(RuntimeError):
    """The display is not running, and no error of its own stopped it, so there is nothing to change the UI state of."""


class CommandToolbar:
    """Borrow the main prompt's application while a command runs on the main thread.

    The display owns terminal input so it can receive cursor position reports. Keys
    typed during execution are saved for the next prompt; Ctrl-C is sent to cmd2's
    normal signal handler. Terminal output goes through prompt-toolkit's stdout
    proxy so that it appears above the toolbar.
    """

    def __init__(self, cmd: "Cmd", *, stream: TextIO | None = None) -> None:
        """Configure a command display using the main prompt's terminal and settings.

        :param cmd: the application whose main prompt's terminal the display borrows
        :param stream: where output goes which is written directly instead of being paged, such as output which fits
                       on the screen. None for whatever cmd.stdout is at the time, as for the command toolbar, whose
                       output follows a command's redirection.
        """
        self.cmd = cmd
        self.stream = stream
        self._stack: contextlib.ExitStack | None = None
        self._pending_output: str | None = None
        self._keys: list[KeyPress] = []
        self._error: BaseException | None = None
        self._ready = threading.Event()
        # A temporary display can be asked to give up the terminal even while it is starting.
        self.pager_close_requested = threading.Event()
        # The threads with a pager open in this display, the last of them on top, and how many threads are about to pause
        # it. Both change only while the application's _pager_lock is held.
        self._paging: list[int] = []
        # The layout and key bindings of each pager which is open, the last of them on top, and what gives the application
        # back what the first of them changed. They change on the display's own thread, or with _pager_lock held once that
        # thread has ended.
        self._open_pagers: list[tuple[Layout, KeyBindings]] = []
        self._under_pagers = contextlib.ExitStack()
        # What other threads write while a pager is open, when rows are reserved for the toolbar
        self._output_hold: OutputHold | None = None
        self._pausers = 0
        # Held while the display is paused, resumed or stopped, which more than one thread can ask for. The suspensions
        # which are in force are counted, and whether the first of them paused the display for the last to resume.
        self._pause_lock = threading.RLock()
        self._suspensions = 0
        self._resume_after_suspensions = False
        # What the display's thread and proxy run in, whose current application session is the main prompt's terminal.
        self._context = contextvars.copy_context()
        self._thread: threading.Thread | None = None
        self._streams: list[ToolbarStream] = []
        self.sigint_hold = SigintHold(cmd)
        self._proxy: StdoutProxy | None = None
        self._serialized = False
        self._lock = threading.RLock()
        self._pausing = False
        # The app session the display runs in, captured once it is entered. Output routed for
        # the legacy fallback is built against it, so a fallback scheduled onto the loop from a
        # context that never entered the session does not fall back to creating a new output --
        # which, on a Windows runner with no real console, raises.
        self._app_session: Any = None
        # Whether a reservation abandoned while a pager was open owes a legacy fallback once the
        # last pager closes. This is read on the display's loop.
        self._legacy_fallback_pending = False
        # Set once the display has stopped after an error. It is reported once and not
        # restarted, so a callback which keeps failing cannot repeat that at every pause.
        self._failed = False
        # What handled a resize of the terminal before this display did, while it does. Used only on the main thread.
        self._previous_resize_handler: Any = None

        session = cmd.main_session
        self.app = session.app
        # Ctrl-Z during a command is handled on the display's thread, where upstream's
        # version would not hold the thread until the job has stopped. The reserved toolbar
        # layers its row release over whatever is installed, so one it put there first is
        # left in place; it releases the rows and then stops the process the same way.
        if "suspend_to_background" not in vars(self.app):
            cast("Any", self.app).suspend_to_background = self._suspend_to_background
        # PromptSession has no public hook for replacing just its input area.
        # Keep this small dependency on its layout shape in one place, and fail
        # explicitly if upstream changes it. Reuse the actual toolbar container,
        # including its visibility filter and support for multiline toolbars.
        root = session.layout.container
        if not isinstance(root, HSplit):
            raise TypeError("Unsupported PromptSession layout")
        self.toolbar = root.children[-1]
        if not (
            isinstance(self.toolbar, ConditionalContainer)
            and isinstance(self.toolbar.content, Window)
            and self.toolbar.content.style == "class:bottom-toolbar"
        ):
            raise RuntimeError("Cannot locate PromptSession bottom toolbar")
        self._toolbar_window = self.toolbar.content
        # The rows the toolbar took when it was last drawn, to begin with by the main prompt.
        # Each run of the application forgets what it drew, and prompt-toolkit leaves the
        # toolbar out until the terminal has reported where its cursor is, which can be after
        # a command's first output. The toolbar is about to take these rows again.
        self._toolbar_height = 0
        self._note_toolbar_height()
        # In reserved mode the command display has nothing of its own to draw -- the toolbar
        # is painted independently into rows outside the scroll region. A full-height filler
        # window would make the renderer reserve the whole usable region and scroll to claim
        # it, carrying command output up and off the screen. A zero-height layout reserves
        # nothing, so command output owns the region and the renderer's frames are no-ops.
        # Legacy rendering still needs the filler to push its scrolling toolbar to the bottom.
        reserved = cmd.reserved_toolbar
        if reserved is not None and reserved.bridge is not None:
            self._layout = self._reserved_layout()
        else:
            self._layout = self._legacy_layout()
        self._display_stack: contextlib.ExitStack | None = None
        # Whether the terminal has yet to say if whatever had it before the display left the cursor partway along a line.
        self._line_may_be_unfinished = False
        # Set while that is not waited for, so that a pager can wait for the answer without looking again and again
        self._line_is_known = threading.Event()
        self._line_is_known.set()
        bindings = KeyBindings()

        @bindings.add("<any>")
        def save_key(event: KeyPressEvent) -> None:
            self._keys.extend(event.key_sequence)

        @bindings.add("c-c")
        def interrupt(event: KeyPressEvent) -> None:  # noqa: ARG001
            # Match the terminal's normal Ctrl-C input flush: cancelled typeahead
            # must not become a command when the main prompt resumes.
            self._keys.clear()
            if sys.platform == "win32":
                # os.kill(..., SIGINT) terminates the process on Windows instead
                # of dispatching Python's signal handler. This reaches only this
                # process, so a console subprocess started by a command keeps
                # running until it is waited on.
                import _thread

                _thread.interrupt_main()
            else:
                # Raw mode clears ISIG, so no signal is generated for us. Signal the
                # foreground process group the way the terminal driver would, since a
                # command may be waiting on a subprocess that shares this group. Pipe
                # processes are excluded because cmd2 starts them in their own session
                # and forwards to them from sigint_handler().
                os.killpg(os.getpgrp(), signal.SIGINT)

        @bindings.add(
            "c-z",
            filter=Condition(lambda: suspend_to_background_supported() and to_filter(session.enable_suspend)()),
        )
        def suspend(event: KeyPressEvent) -> None:
            # This restores cooked mode before stopping the process group and
            # redraws the toolbar after the process resumes.
            event.app.suspend_to_background()

        @bindings.add(Keys.CPRResponse, save_before=lambda _: False)
        def cursor_reported(event: KeyPressEvent) -> None:
            # The display asks for this as it starts. It waits for the answer before it draws the toolbar, writes output
            # above it or stops, so nothing has moved the cursor yet. With reserved rows only stopping waits for it, and
            # the bridge knows whether there has been output since.
            row, column = map(int, event.data[2:-1].split(";"))
            if self._line_may_be_unfinished:
                bridge = self._reserved_bridge()
                if bridge is not None:
                    bridge.note_cursor_column(column)
                elif column > 1:
                    self._end_line()
                    row = min(row + 1, self.app.output.get_size().rows)
                # Last, for a pager which waits for it
                self._line_may_be_unfinished = False
                self._line_is_known.set()
            event.app.renderer.report_absolute_cursor_row(row)

        self._bindings = bindings
        self._suspend_binding = suspend

    @staticmethod
    def _suspend_to_background(suspend_group: bool = True) -> None:
        """Suspend like upstream's ``Application.suspend_to_background()``, from any thread."""
        run_in_terminal(functools.partial(suspend_process_group, suspend_group))

    def _end_line(self) -> None:
        """Give the display rows of its own, below a line which something else left unfinished.

        A renderer takes the cursor to be in the first column when it begins. It draws the toolbar from the start of that
        row, and erases it from there, which would take with it what a program such as ``printf foo`` wrote on the row.
        """
        output = self.app.output
        output.write_raw("\r\n")
        output.flush()

    def _wait_to_know_of_an_unfinished_line(self) -> None:
        """Wait until the terminal has said whether the display began partway along a line, if rows are reserved.

        A pager's first erase deletes that line unless it is known of. Without reserved rows it erases from the cursor on.
        A terminal which does not answer is given as long as prompt-toolkit gives it.
        """
        deadline = time.monotonic() + _CURSOR_REPORT_TIMEOUT
        while self._reserved_bridge() is not None:
            remaining = deadline - time.monotonic()
            # Woken as soon as the answer comes, and now and then to see that the display is still there to take it
            if remaining <= 0 or self._line_is_known.wait(min(remaining, 0.1)):
                return
            self._check_running()

    def _limit_redraws(self, stack: contextlib.ExitStack, own_interval: float | None) -> None:
        """Have a toolbar which takes long drawn less often, for as long as a command display runs.

        :param stack: undoes this as the display stops
        :param own_interval: the shortest time between two redraws which the application has set, if any
        """
        began = began_on_processor = 0.0

        def frame_begins(_app: Application[str]) -> None:
            nonlocal began, began_on_processor
            began, began_on_processor = time.perf_counter(), time.thread_time()

        def frame_ends(app: Application[str]) -> None:
            # What the command goes without is the processor's time. That can be counted in steps much longer than a
            # frame, as on Windows, but is never more than the time which has passed.
            spent = min(time.perf_counter() - began, time.thread_time() - began_on_processor)
            app.min_redraw_interval = _redraw_interval(spent, app.refresh_interval, own_interval)

        self.app.before_render += frame_begins
        stack.callback(self.app.before_render.remove_handler, frame_begins)
        self.app.after_render += frame_ends
        stack.callback(self.app.after_render.remove_handler, frame_ends)

    def _display_started(self, app: Application[str]) -> None:  # noqa: ARG002
        """Report that the display is up and has finished its first frame."""
        self._note_toolbar_height()
        self._ready.set()

    def _display_started_without_app(self) -> None:
        """Report readiness from a render attempt that produced no frame.

        A skipped frame still means the application is running and rendering. Waiting for one
        that commits would make starting the display depend on a cursor-position round trip,
        and a terminal that never answers would never let the command begin.
        """
        self._ready.set()

    def _reserved_bridge(self) -> "PromptToolkitBridge | None":
        """Return the retained bridge, including while below the reservation height floor.

        :return: the bridge, or ``None`` in legacy rendering
        """
        reserved = self.cmd.reserved_toolbar
        if reserved is None:
            return None
        return reserved.bridge

    def _note_toolbar_height(self) -> None:
        """Remember how many rows the toolbar took, if the last frame drew it."""
        info = self._toolbar_window.render_info
        if info is not None:
            self._toolbar_height = info.window_height

    def _toolbar_rows(self) -> int:
        """Return how many rows the toolbar took when it was last drawn."""
        return self._toolbar_height

    def toolbar_rows_to_leave(self) -> int:
        """Return how many rows to leave for the toolbar without measuring it: as many as it last took, at least one."""
        if self.cmd.main_session.bottom_toolbar is None:
            return 0
        return max(1, self._toolbar_rows())

    def start(self) -> None:
        """Start rendering and protect terminal output."""
        stack = contextlib.ExitStack()
        self._stack = stack
        self._ready.clear()
        self._error = None
        try:
            reserved = self.cmd.reserved_toolbar
            if reserved is not None:
                previous_handler = reserved.stopped_handler
                reserved.stopped_handler = self._reservation_stopped
                stack.callback(setattr, reserved, "stopped_handler", previous_handler)
            stack.enter_context(create_app_session(input=self.app.input, output=self.app.output))
            self._app_session = get_app_session()
            stack.callback(setattr, self, "_app_session", None)
            # Only replace terminal streams. In particular, preserve redirected stderr
            # and self.stdout when a nested command has redirected its output to a file.
            for obj, name in ((self.cmd, "stdout"), (sys, "stdout"), (sys, "stderr")):
                stream = getattr(obj, name)
                if stream.isatty():
                    wrapper = ToolbarStream(stream, self._lock, self.sigint_hold)
                    self._streams.append(wrapper)
                    setattr(obj, name, cast(TextIO, wrapper))
                    stack.callback(self._restore_stream, obj, name, wrapper)
            self._context = contextvars.copy_context()
            stack.callback(self._stop_watching_for_resizes)
            self._resume()
        except BaseException:
            # A cleanup that cannot finish is reported by the state it leaves behind -- the
            # display is disabled for the session either way -- and the failure that brought
            # us here is the one worth propagating.
            with contextlib.suppress(Exception):
                self.stop()
            raise

    def _restore_stream(self, obj: Any, name: str, stream: ToolbarStream) -> None:
        # Another thread can have replaced it meanwhile to capture or redirect a command's output. It puts back the original
        # then, once it finds that this display has stopped.
        with self.cmd._pager_lock:
            stream.stopped = True
            if getattr(obj, name) is stream:
                setattr(obj, name, stream.original)

    def _watch_for_resizes(self) -> None:
        """Have the display hear of a resize at once, for as long as it holds a reservation.

        A terminal sets its scroll region back to the whole screen when it is resized. From
        then until the region is installed again, a line of command output written on the last
        row above the toolbar moves on to the toolbar's row, and the next is written over it.
        prompt-toolkit only looks at the size of the terminal twice a second from a thread
        other than the main one, which is where the display runs. The signal comes to the
        main thread, where the command is, and is passed on from there.
        """
        sigwinch = getattr(signal, "SIGWINCH", None)
        if sigwinch is None or threading.current_thread() is not threading.main_thread():
            return
        previous = signal.getsignal(sigwinch)
        # One which is None was installed by something other than Python, and could not be put back.
        # This display's own is still there if another thread paused it.
        if previous is not None and previous != self._resized:
            self._previous_resize_handler = previous
            signal.signal(sigwinch, self._resized)

    def _resized(self, signum: int, frame: Any) -> None:
        """Pass on that the terminal has been resized, to the display and to whatever listened before."""
        # Rendering is where the bridge looks at the size, and asking for it is safe from a
        # signal handler. This runs in the middle of whatever the command is doing, so a loop
        # which has just closed must not become the command's exception.
        with contextlib.suppress(RuntimeError):
            self.app.invalidate()
        if callable(self._previous_resize_handler):
            self._previous_resize_handler(signum, frame)

    def _stop_watching_for_resizes(self) -> None:
        """Put back what handled a resize before, if this is the thread which can.

        Another thread can pause the display and have it go on, and cannot change a handler. It
        leaves this one, which the thread that started the display puts back at the latest as it
        stops it.
        """
        sigwinch = getattr(signal, "SIGWINCH", None)
        if (
            sigwinch is not None
            and threading.current_thread() is threading.main_thread()
            and signal.getsignal(sigwinch) == self._resized
        ):
            signal.signal(sigwinch, self._previous_resize_handler)
            self._previous_resize_handler = None

    def _resume(self) -> None:
        # Until this display has stopped again without an error
        self._note_output_was_seen(False)
        if self._failed:
            return
        self._ready.clear()
        self._error = None
        stack = self._display_stack = contextlib.ExitStack()
        # Legacy rendering erases the display when it stops, so the main prompt can take the
        # toolbar's rows back. Reserved rendering must not: the display draws nothing of its
        # own, so its shutdown erase would only clear the command output below it -- including
        # a line the last command left in progress. Its final frame is a suppressed no-op
        # instead, which leaves that output alone.
        bridge = self._reserved_bridge()
        erase_when_done = bridge is None
        # Replace key_bindings only together with a layout whose focused window prompt-toolkit
        # has not seen with other bindings. It caches the bindings it merges for each focused
        # window, application bindings included, and does not notice this attribute being
        # reassigned, so reusing a window with different bindings would keep the old ones.
        # This layout, the main prompt's, and each pager's all have windows of their own.
        stack.callback(setattr, self.app, "layout", self.app.layout)
        self._apply_display_layout()
        settings: list[tuple[str, object]] = [("key_bindings", self._bindings), ("erase_when_done", erase_when_done)]
        own_interval = self.app.min_redraw_interval
        if bridge is not None:
            # Each write asks for the toolbar to be drawn again, and get_bottom_toolbar() is called for that
            settings.append(("min_redraw_interval", _redraw_interval(0.0, self.app.refresh_interval, own_interval)))
        # A display started for the pager draws on the terminal's alternate screen from its start to its stop. On the
        # screen the pager was opened from, it would draw from the first column of the cursor's row and erase from there
        # as it stopped, taking with it a line which earlier output left unfinished. Leaving the alternate screen puts
        # back that screen and the cursor as they were, and output written meanwhile goes there as it does for the pager.
        # No such display is started while rows are reserved for the toolbar.
        own_screen = self.cmd._pager_display is self
        if own_screen:
            settings.append(("full_screen", True))
        for name, value in settings:
            stack.callback(setattr, self.app, name, getattr(self.app, name))
            setattr(self.app, name, value)
        if bridge is not None:
            self._limit_redraws(stack, own_interval)
        if own_screen:
            renderer = self.app.renderer
            stack.callback(setattr, renderer, "full_screen", renderer.full_screen)
            renderer.full_screen = True
            stack.enter_context(erasing_from_the_second_column(renderer))
            stack.enter_context(moving_down_without_line_breaks(renderer))
        self._line_may_be_unfinished = False
        self._line_is_known.set()
        if not own_screen:
            reserved = self.cmd.reserved_toolbar
            # The application's own output is not the console's while rows are reserved.
            output = self.app.output if reserved is None or bridge is None else reserved.display.terminal.output
            if bridge is not None:
                bridge.await_cursor_column()
            screen_buffer_info = getattr(output, "get_win32_screen_buffer_info", None)
            if screen_buffer_info is None:
                self._line_is_known.clear()
                self._line_may_be_unfinished = True
            else:
                # A Windows console answers at once, and the toolbar is in the first frame there.
                column = screen_buffer_info().dwCursorPosition.X + 1
                if bridge is not None:
                    bridge.note_cursor_column(column)
                elif column > 1:
                    self._end_line()
        self.app.after_render += self._display_started
        stack.callback(self.app.after_render.remove_handler, self._display_started)
        # This is for the proxy, which a display that starts with reserved rows can fall back to.
        self._keep_terminal_raw_while_writing(stack)
        if bridge is not None:
            # Set before the worker's first frame, including after a guest handoff.
            # Recovery at that frame must restore command modes without homing its cursor.
            bridge.set_render_suppressed(True)
            # In reserved mode a frame can be skipped, and the after-render event is withheld
            # for those because nothing reached the terminal. Readiness is a different
            # question -- the display is up either way -- so it hangs on the attempt instead.
            bridge.set_render_attempted_handler(self._display_started_without_app)
            stack.callback(bridge.set_render_attempted_handler, None)
            stack.callback(self._stop_watching_for_resizes)
            self._watch_for_resizes()
        context = contextvars.copy_context()

        def run() -> None:
            _display_thread.active = True
            try:
                self.app.run(pre_run=self._handle_loop_errors, handle_sigint=False, set_exception_handler=False)
            except BaseException as exc:  # noqa: BLE001 - the command's thread is told of whatever it is
                if isinstance(exc, EOFError) and self.app.input.closed:
                    # The terminal's input ended, which stops the display as an ordinary shutdown and resets the
                    # renderer. An EOFError from anywhere else, such as the toolbar's callback, is a failure.
                    return
                # Propagate startup/render failures to the command thread. Stopping after an
                # error in the loop draws a last frame, and a failure there is only a
                # consequence of the error already recorded.
                if self._error is None:
                    self._error = exc
                # prompt-toolkit resets the renderer as an application stops, but not after a failure of its first
                # frame. That frame may have entered the alternate screen and turned on bracketed paste, which would
                # stay so once whatever it left unwritten was written. Resetting leaves them after it. It writes to
                # the terminal, which may be what failed, and the error is already recorded if so.
                with contextlib.suppress(Exception):
                    self.app.renderer.reset()
            finally:
                self._ready.set()
                self._app_exited()

        thread = threading.Thread(target=context.run, args=(run,), name="cmd2-toolbar", daemon=True)
        # A thread can fail to start, as when the process has as many as it may have. Only one which started is
        # for _pause() to wait for, which it does before giving the application back.
        thread.start()
        self._thread = thread
        if not self._ready.wait(timeout=_STARTUP_TIMEOUT):
            # Bounded so a display that never reports itself started fails here instead of
            # holding the command thread forever. The toolbar is cosmetic; a command waiting
            # indefinitely on one is not a trade anyone would choose.
            raise TimeoutError(f"the bottom toolbar did not start within {_STARTUP_TIMEOUT} seconds")
        with self._lock:
            # The display can fail as soon as it has drawn its first frame. It reports that as it stops only once output
            # is routed around the toolbar, and this raises it only if it came before, so both decide under the same lock.
            if self._error is not None:
                raise self._error
            if not self._install_serializers():
                self._install_legacy_proxy(own_screen=own_screen)

    def _install_legacy_proxy(self, *, own_screen: bool = False) -> None:
        """Route output through the native toolbar's erase-and-redraw proxy, unless it is already.

        :param own_screen: True if the display draws on the alternate screen from its start to its stop
        """
        with self._lock:
            if self._proxy is not None:
                return
            # Built with the display's session active. The proxy resolves its output from the
            # current app session; a fallback can be scheduled onto the loop from a context that
            # never entered that session, where the proxy would otherwise create a fresh output
            # and, on a console-less Windows runner, raise.
            token = _current_app_session.set(self._app_session) if self._app_session is not None else None
            try:
                proxy = _ContextStdoutProxy(self._toolbar_rows, own_screen=own_screen)
            finally:
                if token is not None:
                    _current_app_session.reset(token)
            self._proxy = proxy
            self._serialized = False
            for stream in self._streams:
                stream.serializer = None
                stream.proxy = proxy

    @staticmethod
    def _reserved_layout() -> Layout:
        """Build the command display's layout for reserved rendering: nothing of its own."""
        return Layout(HSplit([Window(height=0)]))

    def _legacy_layout(self) -> Layout:
        """Build the command display's layout for legacy rendering: a filler and the toolbar."""
        return Layout(HSplit([Window(height=0), Window(), self.toolbar]))

    def _reservation_stopped(self) -> None:
        """Fall back to the legacy display once the reservation has been physically released.

        The layout swap happens here, unconditionally: it needs no UI loop, and the next
        resume reads it. The reservation can stop while the display is paused for a guest,
        when there is no running loop to switch the live layout on -- swapping only from the
        loop callback would bring the display back as the empty reserved layout with no
        bridge behind it, and the native toolbar would never appear for the rest of the
        command. Routing and the redraw of a display that *is* running need its loop.
        """
        self._layout = self._legacy_layout()
        self._legacy_fallback_pending = True
        if self.app.loop is not None and self.app.is_running:
            self.app.loop.call_soon_threadsafe(self._restore_legacy_display)

    def _apply_display_layout(self) -> None:
        """Put the display's own layout on the application.

        The one place that assignment is made from ``_layout``. The display's layout can
        change while a command runs -- the reservation being abandoned switches it to the
        legacy one -- and everything that hands the application back to the display, whether
        a resume or the pager's exit, comes through here and so picks up whichever it is now.
        """
        self.app.layout = self._layout

    def _restore_legacy_display(self) -> None:
        """Switch a running display over to legacy routing and layout, on its own loop."""
        if self._pausing or not self.app.is_running or self.app.is_done:
            return
        if self._open_pagers:
            # A pager is on screen. Installing the erase-and-redraw proxy or resetting the
            # renderer now would run run_in_terminal under the pager and quit its alternate
            # screen, flashing the command output through. The native toolbar is already
            # unhidden, so a redraw shows it on the pager's bottom row; the rest waits for the
            # pager's exit, which finishes the fallback with the terminal back on the main
            # screen.
            self.app.invalidate()
            return
        self._legacy_fallback_pending = False
        self._install_legacy_proxy()
        self.app.erase_when_done = True
        self._apply_display_layout()
        self.app.renderer.reset()
        self.app.renderer.request_absolute_cursor_position()
        self.app.invalidate()

    def _install_serializers(self) -> bool:
        """Route output straight to the terminal when a reservation is holding the toolbar.

        The stdout proxy exists to put output above a toolbar that scrolls with the screen:
        it erases the toolbar, prints, and draws it again. A reserved toolbar does not scroll,
        so none of that is needed -- and doing it anyway would reintroduce exactly the flicker
        the reservation removes.

        :return: whether serialized writing was installed
        """
        reserved = self.cmd.reserved_toolbar
        if reserved is None or reserved.bridge is None:
            return False
        self._output_hold = OutputHold(reserved.lock)
        with self._lock:
            self._serialized = True
            for stream in self._streams:
                stream.serializer = SerializedTerminalWriter(
                    stream.original,
                    reserved.lock,
                    reserved.bridge,
                    output=reserved.display.terminal.output,
                    hold=self._output_hold,
                )
        # While the command display owns the terminal it has nothing of its own to draw, so its
        # renderer frames are suppressed: emitting one would reserve the usable height and
        # scroll command output off the screen. The toolbar is painted independently.
        self._set_render_suppressed(True)
        return True

    def _set_render_suppressed(self, suppressed: bool) -> None:
        """Turn the renderer's own frames off while the command display owns the terminal.

        Off for ordinary command output, which the empty command display must not repaint; on
        again for the pager, whose full screen must render, and for the main prompt once the
        display has given the terminal back.

        The bridge is asked for whether or not the reservation is active. A terminal that
        shrank below the two-row floor mid-command has an inactive reservation but a live
        bridge, and clearing suppression when the command ends must still reach it --
        otherwise the main prompt stays suppressed and invisible once the terminal grows back.
        """
        bridge = self._reserved_bridge()
        if bridge is not None:
            bridge.set_render_suppressed(suppressed)

    def _keep_terminal_raw_while_writing(self, stack: contextlib.ExitStack) -> None:
        """Leave the terminal raw while output is written above the toolbar, until the stack closes.

        Output goes above the toolbar through run_in_terminal(), which hands the terminal over in cooked mode, as to a
        program which reads lines from it. Writing needs no such thing. In cooked mode the terminal driver itself would act
        on a Ctrl-Z or Ctrl-C typed meanwhile, and echo what is typed. Ctrl-Z would then stop the job at once, where the
        display's own stop waits for the replies to its cursor position requests, and a reply still on its way would go to
        the shell. Ctrl-Z itself still hands the terminal over in cooked mode, for a shell which does not set its own.
        """
        terminal_input = self.app.input
        own = vars(terminal_input).get("cooked_mode")
        cooked_mode = terminal_input.cooked_mode

        def cooked_mode_unless_writing() -> contextlib.AbstractContextManager[None]:
            return contextlib.nullcontext() if _writing_above_toolbar.get() else cooked_mode()

        cast("Any", terminal_input).cooked_mode = cooked_mode_unless_writing
        if own is None:
            stack.callback(vars(terminal_input).pop, "cooked_mode", None)
        else:
            stack.callback(setattr, terminal_input, "cooked_mode", own)

    def _handle_loop_errors(self) -> None:
        """Stop the display on the first unhandled error in its event loop.

        prompt-toolkit's own handler prints the traceback and waits for Enter, which would
        hold up a command that is still running. With no handler at all, asyncio logs each
        error to stderr. That write goes through the stdout proxy, whose redraw of the
        toolbar calls a failing ``get_bottom_toolbar()`` again, so a single faulty callback
        buries the command's output in tracebacks for as long as the command runs.
        """
        asyncio.get_running_loop().set_exception_handler(self._loop_error)

    def _loop_error(self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:  # noqa: ARG002
        """Record the first error for the command thread and end the display.

        ``_resume()`` raises it if the display has not finished starting. After that,
        ``_app_exited()`` reports it once.
        """
        if "handle" in context and not self.app.is_running:
            # A callback failed once the application had ended, which is no failure of the display. On a legacy Windows
            # console, letting go of the key which closed the pager is input as well. prompt-toolkit then goes on to wait
            # for more, which the loop refuses while it closes.
            return
        if self._error is None:
            self._error = context.get("exception") or RuntimeError(context.get("message", "unknown error"))
        self._exit()

    def _app_exited(self) -> None:
        """Give the terminal back to the streams when the display stops on its own.

        ``_ready`` is set as soon as the first frame renders, so a failure after that is
        never seen by the command thread waiting in ``_resume()``. The display is gone at
        that point and its stdout proxy can no longer reach the terminal, so anything
        written through it would be discarded without a trace.
        """
        if self._pausing:
            # A deliberate pause restores the streams itself, in the right order.
            return

        if self._output_hold is not None:
            # A pager was open, and its screen is gone with the display. What other threads wrote meanwhile
            # comes before what they write from now on. A terminal which does not take it has gone away too.
            with contextlib.suppress(Exception):
                self._output_hold.release()
        self._set_render_suppressed(False)
        with self._lock:
            # Leave self._proxy set so that the next _pause() still drains and closes
            # it. With the display gone, its worker writes to the terminal directly.
            started = self._is_displayed
            for stream in self._streams:
                stream.proxy = None
                stream.serializer = None

        # A proxy exists only once _resume() has handed startup failures to the command
        # thread, so reporting here does not duplicate the exception it raises.
        if started and self._error is not None:
            self._report_failure(self._error)

    def _report_failure(self, error: BaseException) -> None:
        """Say once that the command carries on without its toolbar."""
        if not self._failed:
            self._failed = True
            self.cmd.perror(f"Bottom toolbar stopped after an error: {error!r}")

    def _exit(self) -> None:
        """Stop the display unless it has already stopped on its own.

        Application.exit() raises once the result is set, and this runs later than the
        check that scheduled it. Any exception here would reach the loop's default
        handler, which prints a traceback over the terminal.

        Output queued before this does not need draining: Application.run_async() waits
        for cursor position reports and for run_in_terminal() calls still in flight
        before its loop closes.
        """
        if self.app.is_running and not self.app.is_done:
            self.app.exit()

    def _pause(self) -> None:
        self._pausing = True
        # Render suppression stays on until the display has fully stopped: its final frame at
        # shutdown must be the suppressed no-op, not an emitted one that erases the command
        # output. _finish_pause lifts it, once the terminal is the main prompt's again.
        started = False
        try:
            try:
                # Hold off other threads while the proxy drains so their output is never
                # handed to a proxy whose worker has already stopped. Writes that arrive
                # after this go straight to the terminal, still in order.
                with self._lock:
                    started = self._is_displayed
                    try:
                        if self._proxy is not None:
                            self._proxy.flush()
                            self._proxy.close()
                    finally:
                        self._proxy = None
                        self._serialized = False
                        for stream in self._streams:
                            stream.proxy = None
                            # Nothing to drain: a serialized write reaches the terminal
                            # before it returns, so there is no queued work to lose.
                            stream.serializer = None
            finally:
                # The lock is released before joining, since the toolbar thread may be
                # blocked writing through a stream that is waiting on it.
                loop = self.app.loop
                if self.app.is_running and loop is not None:
                    # The display can stop on its own once it has been found running here, and a loop which is closed
                    # takes nothing. It has stopped then, which is all that was to be asked of it.
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(self._exit)
                if self._thread is not None:
                    # Bounded, so a render callback blocked inside the display cannot hold the
                    # thread that is tearing it down. One which an earlier pause gave up on has had
                    # its time, and is only looked at again.
                    given_up = self.cmd._display_holding_terminal is self
                    self._thread.join(timeout=0 if given_up else _SHUTDOWN_TIMEOUT)
                    if self.thread_is_alive:
                        self._abandon_stuck_display()
                self._finish_pause()
        finally:
            self._pausing = False
        if started and self._error is not None:
            # The display stopped after an error of its own, and may have done so once this had begun to pause it. Then
            # _app_exited() left the streams to this, and the report with them.
            self._report_failure(self._error)
        elif started:
            self._note_output_was_seen(True)

    def _note_output_was_seen(self, seen: bool) -> None:
        """Tell the bridge whether all that the command has written until now went through it, if rows are reserved.

        The next prompt has the terminal asked where the cursor is otherwise, and waits for the answer. What another program
        wrote while it had the terminal does not count: the display finds out as it resumes.
        """
        bridge = self._reserved_bridge()
        if bridge is not None:
            bridge.note_output_was_seen(seen)

    def _finish_pause(self) -> None:
        """Give the borrowed application back and hand over the keys typed meanwhile.

        Only safe once the display's thread has ended: until then it is still using the layout
        and key bindings this puts back.
        """
        # The display has stopped, so its frames no longer need suppressing. The terminal is
        # the main prompt's again, and the prompt must render for real.
        self._set_render_suppressed(False)
        self._thread = None
        # Write any window title whose callback the display's loop didn't run. The display has
        # stopped, so this can't interleave with its rendering.
        self.cmd._flush_pending_window_title_quietly()
        # Return the borrowed application to the main prompt, including on proxy failures.
        # The upstream toolbar owned a separate application.
        if self._display_stack is not None:
            self._display_stack.close()
            self._display_stack = None
        # Application.run() saves its unprocessed queue before the thread exits. Those keys
        # arrived after the ones handled by save_key().
        pending_keys = get_typeahead(self.app.input)
        store_typeahead(self.app.input, self._keys + pending_keys)
        self._keys.clear()

    def complete_abandoned_shutdown(self) -> bool:
        """Finish the teardown a timed-out pause could not do, if the thread has since ended.

        A pause that gave up left the application as the running thread expected to find it:
        its layout, its key bindings, its erase-on-done setting. Once the thread is gone that
        state belongs to nobody, and the next prompt would otherwise render as the command
        display.

        :return: whether the display has now been fully torn down
        """
        if self.thread_is_alive:
            return False
        self._finish_pause()
        return True

    def _abandon_stuck_display(self) -> None:
        """Report that the display did not stop, and refuse to pretend it did.

        A pause that timed out relinquished nothing. The thread is still inside the
        application: still rendering, still reading input. Everything that would normally
        follow a pause assumes the opposite -- the caller hands the terminal to a guest, the
        borrowed layout and key bindings go back to the main prompt, and the display object is
        dropped at the end of the command. Each of those would be acting on an application
        that is still running.

        So nothing further happens here. The application's state is left as the running thread
        expects to find it, and the failure is raised rather than reported and swallowed,
        because only the caller knows what it was about to do with the terminal.

        The refusal is recorded on the application rather than on this object, which the next
        command replaces. The thread outlives it, and one terminal cannot have two input
        readers -- so the application keeps a reference to the display that did not let go,
        and refuses to hand the terminal anywhere until it does.

        :raises _DisplayStillRunningError: always
        """
        self.cmd._command_toolbar_disabled = True
        self.cmd._display_holding_terminal = self
        raise _DisplayStillRunningError(f"the bottom toolbar did not stop within {_SHUTDOWN_TIMEOUT} seconds")

    def stop(self) -> None:
        """Flush output, stop rendering, and restore the terminal and its streams."""

        def restore_streams() -> None:
            if self._stack is not None:
                self._stack.close()
                self._stack = None

        def write_pending_output() -> None:
            # The text has been taken as shown, so it is written whatever else failed.
            if self._pending_output is not None:
                text, self._pending_output = self._pending_output, None
                self.cmd._write_pager_output(text, self._direct_stream(None))

        # Any step can fail, as writing what is left of a stream's output does once the terminal has gone away. Each is
        # still taken before the error is raised, so the main prompt's application and the streams are given back.
        with self._pagers_closed(), self._pause_lock, contextlib.ExitStack() as steps:
            steps.callback(write_pending_output)
            steps.callback(restore_streams)
            steps.callback(self._pause)
            for stream in reversed(self._streams):
                steps.callback(stream.buffer.finish)

    @property
    def thread_is_alive(self) -> bool:
        """Whether the display's thread is still running."""
        return self._thread is not None and self._thread.is_alive()

    @property
    def _is_displayed(self) -> bool:
        """Whether output is routed around the toolbar, which it is from when the display has started until it pauses."""
        return self._proxy is not None or self._serialized

    @property
    def is_active(self) -> bool:
        """Whether the display currently owns the terminal."""
        return self._is_displayed and self.app.is_running

    @property
    def failed(self) -> bool:
        """Whether the display reported an error after startup."""
        return self._failed

    def _call_in_ui(self, func: Callable[[], _R]) -> _R:
        """Change UI state on its event loop, propagating failures to the command."""
        values: list[_R] = []
        errors: list[BaseException] = []
        # Given up once func has returned. A Ctrl-C which arrives while the main thread waits for a Future or an Event can
        # leave the lock within it held, and the display's thread would wait for that for good. This is only a lock.
        unanswered = threading.Lock()
        unanswered.acquire()

        def call() -> None:
            try:
                values.append(func())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                unanswered.release()

        loop = self.app.loop
        stopped = loop is None
        if loop is not None:
            try:
                loop.call_soon_threadsafe(call)
            except RuntimeError:
                # The display stopped once its loop had been found here, and a loop which is closed takes nothing.
                stopped = True
        if stopped:
            # The display has stopped. If an error of its own stopped it, that is what the caller is
            # told, as it is when the display stops before it has answered.
            if self._error is not None:
                raise self._error
            raise _NotRunningError("Toolbar is not running")
        while not unanswered.acquire(timeout=0.1):
            self._check_running()
        if errors:
            raise errors.pop()
        return values.pop()

    def _check_running(self) -> None:
        if not self.thread_is_alive:
            if self._error is not None:
                raise self._error
            raise EOFError

    def pager_columns(self) -> int:
        """Return how many columns of a line page() shows on a row, which is the width to render text for it at."""
        return text_columns(self.app.output.get_size().columns)

    def pager_size(self) -> Size | None:
        """Measure the terminal, giving up a standalone display if its size is unavailable."""
        try:
            return self.app.output.get_size()
        except Exception as exc:
            if self.cmd._pager_display is not self:
                raise
            self.cmd._disable_pager_display(exc)
            return None

    @property
    def _is_for_this_thread(self) -> bool:
        """Whether this display was started for a pager of the current thread, and not for a command or another thread."""
        return self.cmd._pager_display is self and self.cmd._pager_display_owner == threading.get_ident()

    def _direct_stream(self, stream: TextIO | None) -> TextIO:
        """Return what to write to for output which is written directly instead of being paged.

        :param stream: the stream which the output is for, or None for the one this display was started with
        """
        if stream is None:
            stream = self.cmd.stdout if self.stream is None else self.stream
        # The display can have wrapped it since. Text written to the wrapper goes above the display.
        # A ToolbarStream takes the place of a stream without being one to a type checker.
        return next((cast(TextIO, wrapper) for wrapper in self._streams if wrapper.original is stream), stream)

    def _direct_output(self, text: str, stream: TextIO) -> str:
        """Prepare the terminal text for both measurement and writing. The pager is given _pager_text() instead."""
        text = writable(text, styled=not is_legacy_console(self.app.output))
        encoding = getattr(stream, "encoding", None)
        if not isinstance(encoding, str) or text.isascii():
            return text
        # UTF-8 can represent everything except surrogate code points, which can occur in filenames.
        if encoding == "utf-8" and not re.search(r"[\ud800-\udfff]", text):
            return text
        errors = getattr(stream, "errors", None) or "strict"
        try:
            return text.encode(encoding, errors=errors).decode(encoding, errors=errors)
        except UnicodeEncodeError:
            # Match the fallback in _write_pager_output() when the stream rejects the text.
            return text.encode(encoding, errors="backslashreplace").decode(encoding)
        except LookupError:
            # The stream names a codec or an error handler which Python does not have, and is given the text as it is.
            return text

    def _pager_text(self, text: str) -> str:
        """Return the text for the pager to show, with what the display cannot encode as backslash escapes.

        prompt-toolkit writes to a terminal's stream in that stream's encoding, and a character which the encoding lacks
        as a question mark, which says nothing of what it was. Output written directly has a backslash escape for it. The
        stream which that goes to need not be the display's, so its encoding is not the one which matters here.
        """
        output = self.app.output
        # A legacy Windows console is written to as UTF-16, whatever its stream's encoding is.
        if text.isascii() or is_legacy_console(output):
            return text
        # An output can have a stream with no encoding, or one which names no codec, which it writes text to as it is.
        with contextlib.suppress(AttributeError, LookupError):
            encoding = output.encoding()
            if isinstance(encoding, str):
                try:
                    text.encode(encoding)
                except UnicodeEncodeError:
                    return text.encode(encoding, errors="backslashreplace").decode(encoding)
        return text

    def write_output(self, text: str, stream: TextIO | None = None) -> None:
        """Write the captured text safely, stripping styles on legacy consoles."""
        stream = self._direct_stream(stream)
        self.cmd._write_pager_output(self._direct_output(text, stream), stream)

    def write_if_fits(
        self, text: str, size: Size, *, chop: bool, toolbar_height: int = 0, stream: TextIO | None = None
    ) -> bool:
        """Write text directly if it fits with room for the toolbar and cursor."""
        stream = self._direct_stream(stream)
        text = self._direct_output(text, stream)
        # output_fits() drops the final newline. The cursor can share the first toolbar row. Earlier output, which need
        # not have gone through cmd2, may have left the cursor partway along its row, where the text's first line begins.
        reserved_rows = toolbar_height or int(text.endswith("\n"))
        if not output_fits(text, size.columns, max(0, size.rows - reserved_rows), chop=chop, may_continue_a_line=True):
            return False
        if self._stack is not None and self._is_for_this_thread:
            # A temporary display was started for the pager, and the text fits after all: the toolbar is shorter than
            # when it was last drawn, or the terminal grew. Wait for stop() to restore stdout, so that the display's
            # proxy cannot end an unfinished line as it stops. A signal handler can have paged some while the pager is open.
            self._pending_output = (self._pending_output or "") + text
        else:
            self.cmd._write_pager_output(text, stream)
        return True

    def page(self, text: str, *, chop: bool, stream: TextIO | None = None) -> bool:
        """Show a pager above the same toolbar without starting another input reader.

        :param text: what to show, rendered for a terminal of pager_columns() columns
        :param chop: True to cut lines off at the edge of the screen, False to wrap them
        :param stream: where the text goes if it is written directly. None for the stream which the display was started
                       with, or cmd.stdout for the command toolbar.
        :return: False if the display failed or gave up the terminal before showing the text.
                 The caller then needs to deliver the text another way. True otherwise.
        """
        size = self.pager_size()
        if size is None:
            return False
        try:
            self._page(text, size, chop=chop, stream=stream)
        except BaseException as exc:
            if exc is self._error:
                # The display stopped after an error of its own, such as one from the toolbar's callback, and has
                # reported it. That includes an EOFError which the callback raised. The command carries on without a
                # toolbar, and so without the pager it draws. That can be before the pager opens: the text was rendered
                # since the toolbar was found running.
                thread = self._thread
                if thread is not None:
                    # An error met while the toolbar was measured for the pager ends the display, which takes
                    # a moment more. The terminal is the command's once it has, to show the text some other way.
                    thread.join(timeout=_SHUTDOWN_TIMEOUT)
                return False
            if isinstance(exc, (EOFError, _NotRunningError)):
                # Input ended or another reader requested the terminal before the pager could show the text.
                return False
            raise
        return True

    def _page(self, text: str, size: Size, *, chop: bool, stream: TextIO | None) -> None:
        """Write the text if it fits on the screen, and show it in a pager until that is closed if not."""

        def measure_toolbar() -> int:
            reserved = self.cmd.reserved_toolbar
            if reserved is not None and reserved.is_active:
                # The size already leaves out the rows which are reserved for the toolbar.
                return 0
            if not self.app.renderer.height_is_known:
                # prompt-toolkit leaves the toolbar out until the terminal has reported where its cursor is,
                # and it measures no rows until then. It is about to take the rows it took when it was last
                # drawn, and whatever is written above it now scrolls up by as many. One which has not been
                # drawn yet takes a row at least, which is what the stdout proxy leaves for it too.
                return max(1, self._toolbar_rows())
            try:
                return self.toolbar.preferred_height(size.columns, size.rows).preferred
            except Exception as exc:
                # The toolbar's callback raised, as it would have for the next frame. The display ends as it
                # does then, and the command is told of the error it ended after, which page() takes as that.
                self._loop_error(asyncio.get_running_loop(), {"exception": exc})
                raise

        # Measuring the toolbar can invoke its callback; keep that work on the
        # UI thread along with rendering and layout changes.
        toolbar_height = self._call_in_ui(measure_toolbar)
        if self.write_if_fits(text, size, chop=chop, toolbar_height=toolbar_height, stream=stream):
            return

        pager = Pager(self._pager_text(text), chop=chop)
        # The pager ignores a key it has no use for without waiting to see what follows it. A binding
        # which waited would never be reached.
        pager.bindings.add(
            "c-z",
            filter=Condition(lambda: suspend_to_background_supported() and to_filter(self.cmd.main_session.enable_suspend)()),
            eager=True,
        )(self._suspend_binding)
        with self._paging_here():
            try:
                shown = not self._pausers and self._show_pager(pager)
            except _NotRunningError:
                if self._is_for_this_thread or not self.pager_close_requested.is_set():
                    raise
                shown = False
            if not shown:
                # As from a display of the pager's own, the text is written before the next reader has the terminal.
                self.write_output(text, stream)

    def _show_pager(self, pager: Pager) -> bool:
        """Show a pager until it is closed, by its reader or for another thread which is about to pause the display.

        :param pager: a pager which has not been shown
        :return: False if the display is to pause and the pager has not been drawn, True otherwise
        """
        opened = (Layout(HSplit([pager.container, self.toolbar]), focused_element=pager.text), pager.bindings)

        def enter() -> None:
            if self.pager_close_requested.is_set():
                raise _NotRunningError("The terminal was requested before the pager opened")
            # This comes first, so that leave() undoes as much of the rest as was done if some of it fails.
            self._open_pagers.append(opened)
            if len(self._open_pagers) == 1:
                self._lend_to_pagers()
            else:
                self.app.renderer.erase(leave_alternate_screen=False)
            self.app.layout, self.app.key_bindings = opened
            self.app.invalidate()

        def leave() -> None:
            if self._open_pagers and self._open_pagers[-1] is opened:
                # Only the command toolbar's display goes back to the screen the pager was opened from.
                back = len(self._open_pagers) == 1 and self.cmd._pager_display is not self
                try:
                    self.app.renderer.erase(leave_alternate_screen=back)
                except BaseException:
                    # An erase can fail before quitting the alternate screen. Complete upstream's
                    # mode/buffer cleanup before returning the main-screen reservation; never
                    # retry the erase itself, which may already have changed visible output.
                    reserved = self.cmd.reserved_toolbar
                    with (
                        contextlib.suppress(Exception),
                        reserved.lock.transaction("pager cleanup") if reserved is not None else contextlib.nullcontext(),
                    ):
                        self.app.renderer.reset(leave_alternate_screen=back)
                    raise
                finally:
                    self._forget_pager(opened)
                if self._legacy_fallback_pending and not self._open_pagers:
                    # A reservation abandoned while the pager was open left this until the terminal was
                    # back on the main screen.
                    self._restore_legacy_display()
                else:
                    self.app.renderer.request_absolute_cursor_position()
                    self.app.invalidate()
            else:
                self._forget_pager(opened)

        # Given up once the pager has closed. It is a lock for the reason _call_in_ui() gives.
        still_open = threading.Lock()
        still_open.acquire()
        close_error: BaseException | None = None

        def close() -> None:
            nonlocal close_error
            # Switch bindings before the next key is processed, preserving
            # typeahead sent in the same terminal read as the pager's quit key.
            try:
                leave()
            except BaseException as exc:  # noqa: BLE001
                # Deliver callback failures to the waiting command, rather than leaving it
                # blocked while the event loop merely logs the exception.
                close_error = exc
            finally:
                if not pager.closed.is_set():
                    pager.closed.set()
                    still_open.release()

        pager.on_close = close
        input_ended = False

        try:
            self._wait_to_know_of_an_unfinished_line()
            self._call_in_ui(enter)
            try:
                while not still_open.acquire(timeout=0.1):
                    self._check_running()
                    if self.pager_close_requested.is_set() or self._pausers:
                        break
            except EOFError as exc:
                if exc is self._error:
                    # The toolbar's callback raised it, which is a failure like any other.
                    raise
                # The terminal's input ended while the pager was open, which ends the display as an ordinary
                # shutdown. Nothing more can be read of the text, so the pager is as good as closed, and the
                # command carries on as it does when that happens while no pager is open. That is unless the
                # pager was never drawn, which is checked below.
                input_ended = True
            if close_error is not None:
                raise close_error
        finally:
            stopped = not self.thread_is_alive
            if not stopped:
                try:
                    self._call_in_ui(leave)
                except BaseException:
                    # The display can stop before it is asked, or before it answers. That is no failure to
                    # page what a reader has closed the pager on, and the output is not to be shown again.
                    if self.app.loop is not None and self.thread_is_alive:
                        raise
                    stopped = True
            if stopped:
                # The application's shutdown already reset the renderer.
                with self.cmd._pager_lock:
                    self._forget_pager(opened)

        # Check after leaving the layout so a pending redraw cannot race this decision.
        # Each pager has a fresh window whose render_info is unset until it is drawn. A display whose input ended
        # erases its screen as it stops rather than drawing it again, so a pager it never drew stays so.
        if pager.text.window.render_info is None:
            if self.pager_close_requested.is_set():
                raise _NotRunningError("The terminal was requested before the pager was drawn")
            if input_ended:
                # The text has not been shown, and page() has it delivered another way.
                raise EOFError
            return not self._pausers
        # The thread which this display was started for can be done with it just as another one opens a pager there. Nobody
        # has asked for the terminal then, nor closed that pager, so its text counts as not shown.
        borrowed = self.cmd._pager_display is self and not self._is_for_this_thread
        return pager.closed.is_set() or self.pager_close_requested.is_set() or not (borrowed and self._pausers)

    def _lend_to_pagers(self) -> None:
        """Set the application up for pagers, and the terminal for the first of them, until the last has closed."""
        renderer = self.app.renderer
        lent = self._under_pagers
        if self._output_hold is not None:
            # First, so that it is given up last: once the terminal is back on the screen the pager was
            # opened from, with the toolbar's rows reserved there, and before the command goes on.
            lent.callback(self._output_hold.release)
            self._output_hold.start()
        bridge = self._reserved_bridge()
        if bridge is not None:
            # The erase below deletes whole lines from the cursor's row, before the pager
            # switches to its own screen. Move past a line of command output still in
            # progress there, as before a nested prompt, or that line is deleted with them.
            bridge.finish_command_output()
        # The pager has a full screen of its own to draw, so the render suppression that
        # keeps ordinary command frames from touching the terminal has to come off for the
        # duration -- otherwise the pager swaps in its layout and nothing is ever painted.
        # It comes back even after a failed erase or cursor request, which must return
        # ownership of unfinished lines to the command.
        lent.callback(self._set_render_suppressed, True)
        self._set_render_suppressed(False)
        # A display started for the pager is on the alternate screen already, and stays there.
        renderer.erase(leave_alternate_screen=False)
        reserved = self.cmd.reserved_toolbar
        if reserved is not None:
            # The very first pager layout must see the physical size. Releasing from
            # enter_alternate_screen during replay is too late: that frame was measured.
            lent.enter_context(reserved.suspended(defer_band_clear=True))
        # The layout is not restored from a saved copy: the display's own can change while a
        # pager is open, and this applies the current one.
        lent.callback(self._apply_display_layout)
        for name in ("key_bindings", "editing_mode", "full_screen"):
            lent.callback(setattr, self.app, name, getattr(self.app, name))
        lent.callback(setattr, renderer, "full_screen", self.app.full_screen)
        # Pagers have a screen of their own to draw on and erase.
        lent.enter_context(erasing_from_the_second_column(renderer))
        lent.enter_context(moving_down_without_line_breaks(renderer))
        self.app.editing_mode = EditingMode.EMACS
        self.app.full_screen = renderer.full_screen = True

    def _forget_pager(self, opened: tuple[Layout, KeyBindings]) -> None:
        """Give the application to the pager which is on top without this one, or back to the display after the last.

        The pagers of several threads can open at the same moment, and close in any order.
        """
        if opened not in self._open_pagers:
            return
        self._open_pagers.remove(opened)
        try:
            if self._open_pagers:
                self.app.layout, self.app.key_bindings = self._open_pagers[-1]
            else:
                # Told of an error which is being raised, a reservation that cannot be taken back does not replace it
                self._under_pagers.__exit__(*sys.exc_info())
        finally:
            self._forget_merged_bindings()

    def _forget_merged_bindings(self) -> None:
        """Have prompt-toolkit let go of the key bindings it has merged, once a pager's are among them.

        It keeps the bindings it merges for each of the last few windows to have had the focus, with the
        window and every control of its layout. A pager's bindings, window and controls lead to its text
        and to the styles of each line of it, which take as much memory as the output paged. They would be
        kept until as many other windows had been focused, which here is as many more pagers.

        prompt-toolkit has no public way to drop them, so this reaches for the cache itself, and leaves it
        alone if it is not where it is expected. The bindings of the other layouts are merged again when
        a key is next pressed.
        """
        cache = getattr(getattr(self.app.key_processor, "_bindings", None), "_cache", None)
        if isinstance(cache, SimpleCache):
            cache.clear()

    @contextlib.contextmanager
    def _pagers_closed(self) -> Generator[None]:
        """Close the pagers which other threads have open in this display, and let none open, while it is paused.

        A pager gives the application back the settings it found, and those have to be this display's own. Once the
        display had paused, the main prompt would be left with them. Once it had also resumed, the pager's thread would
        wait for good for keys which no longer reach it.
        """
        counted = False

        def let_pagers_open() -> None:
            if counted:
                with self.cmd._pager_lock:
                    self._pausers -= 1

        finish = self.cmd._display_protection.finishing(let_pagers_open)
        with finish, finish:
            with self.cmd._display_protection, self.cmd._pager_lock:
                self._pausers += 1
                counted = True
            with self.cmd._pager_lock:
                # A thread cannot wait for a pager of its own, as when a signal handler it runs suspends the toolbar.
                # Bounded, since a pager closes on the display's thread, which a toolbar callback can hold for good. That
                # keeps the display from pausing as well, and pausing it then reports that.
                self.cmd._pager_condition.wait_for(
                    lambda: all(thread == threading.get_ident() for thread in self._paging), timeout=_SHUTDOWN_TIMEOUT
                )
            yield

    @contextlib.contextmanager
    def _paging_here(self) -> Generator[None]:
        """Keep other threads from pausing this display until the current thread has given back what its pager borrows."""
        registered = False

        def let_the_display_pause() -> None:
            if registered:
                with self.cmd._pager_lock:
                    self._paging.remove(threading.get_ident())
                    self.cmd._pager_condition.notify_all()

        finish = self.cmd._display_protection.finishing(let_the_display_pause)
        with finish, finish:
            with self.cmd._display_protection, self.cmd._pager_lock:
                if not self._is_displayed:
                    raise _NotRunningError("The display paused before the pager opened")
                self._paging.append(threading.get_ident())
                registered = True
            yield

    @contextlib.contextmanager
    def suspend(self) -> Generator[None]:
        """Temporarily restore ordinary terminal access, including nested suspensions and those of several threads.

        Whether output is proxied or serialized, what has to stop is the display: its renderer
        draws and its input reader reads, and a guest given the terminal alongside either of
        them is sharing it rather than owning it.
        """
        counted = False

        def end_suspension() -> None:
            if counted:
                with self._pause_lock:
                    self._suspensions -= 1
                    if self._resume_after_suspensions and not self._suspensions:
                        self._resume_after_suspensions = False
                        self._resume_unless_stopped()

        finish = self.cmd._display_protection.finishing(end_suspension)
        with finish, finish:
            with self._pagers_closed(), self.cmd._display_protection, self._pause_lock:
                self._suspensions += 1
                counted = True
                if self._is_displayed:
                    self._pause()
                    self._resume_after_suspensions = True
            yield

    def _resume_unless_stopped(self) -> None:
        """Resume the display after a suspension, unless its command has ended meanwhile."""
        if self._stack is None:
            # The command ran on another thread, and the main prompt has its application back.
            return
        try:
            # The suspension can end on another thread, whose current session is not this terminal's. The proxy would
            # write what follows to that one's output, over the toolbar.
            self._context.copy().run(self._resume)
        except Exception as exc:  # noqa: BLE001
            # The toolbar is cosmetic. A display that cannot come back must not fail
            # the command which paused it, nor escape cmdloop() from command
            # finalization. The command carries on without one, and stop() still
            # returns the borrowed application to the main prompt.
            if self.thread_is_alive:
                # It took too long to start, and can still do so. Nothing would stop it for the next
                # program which is given the terminal, so it is stopped now. One which does not stop
                # either is remembered, and the terminal is given to nothing until it has.
                with contextlib.suppress(_DisplayStillRunningError):
                    self._pause()
            self._report_failure(exc)
