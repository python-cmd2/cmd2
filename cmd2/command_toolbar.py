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
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import TYPE_CHECKING, Any, TextIO, TypeVar, cast

from prompt_toolkit.application import Application, create_app_session, run_in_terminal
from prompt_toolkit.application.current import _current_app_session, get_app_session
from prompt_toolkit.cache import SimpleCache
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition, to_filter
from prompt_toolkit.input.typeahead import get_typeahead, store_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.containers import ConditionalContainer
from prompt_toolkit.output import Output
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.patch_stdout import StdoutProxy
from prompt_toolkit.renderer import Renderer
from prompt_toolkit.utils import get_cwidth, suspend_to_background_supported

from .pager import Pager, output_fits, text_columns, writable
from .toolbar.managed_output import SerializedTerminalWriter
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

    vars(output)["erase_down"] = erase_down
    try:
        yield
    finally:
        vars(output).pop("erase_down", None)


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

    vars(output)["write"] = write_or_move_down
    try:
        yield
    finally:
        vars(output).pop("write", None)


def is_legacy_console(output: Output) -> bool:
    """Return whether an output is a legacy Windows console, which shows an escape sequence as text.

    It gets prompt-toolkit's Win32Output which, unlike its other Windows outputs, has no vt100
    output to write escape sequences with.

    :param output: the output of a prompt-toolkit application
    """
    return hasattr(output, "get_win32_screen_buffer_info") and not hasattr(output, "vt100_output")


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


class _DisplayStillRunningError(RuntimeError):
    """Raised when the display's thread did not finish within its timeout.

    Nothing was relinquished: the thread is still inside the application, so whatever was
    about to be done with the terminal must not be.
    """


class _ContextStdoutProxy(StdoutProxy):
    """Print above the toolbar from its isolated application session, keeping unfinished lines.

    prompt-toolkit draws the toolbar starting at the cursor, and erases it from the first
    column of that row before printing anything more. Output which stopped in the middle of
    a line, such as ``Working...`` or a progress line ending in a carriage return, would be
    erased with it. So a line left unfinished is ended on the screen, which gives the toolbar
    a row of its own, and it is continued from where it stopped when more output arrives.
    """

    def __init__(self, toolbar_rows: Callable[[], int] = lambda: 1) -> None:
        """Start printing above a toolbar.

        :param toolbar_rows: returns how many rows the toolbar takes below the output
        """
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
            loop.call_soon_threadsafe(lambda: run_in_terminal(write_and_flush, in_executor=False))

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


class ToolbarStream:
    """Keep a stable stream identity across suspensions and cmd2 redirections.

    Output has three possible destinations, in priority order. A *serializer* is installed in
    reserved mode: the toolbar sits in rows withheld from scrolling, so output goes straight
    to the terminal under the terminal transaction rather than through a proxy that erases the
    toolbar and draws it again. A *proxy* is prompt-toolkit's, used in legacy rendering to put
    output above a toolbar that does scroll. With neither, the terminal stream itself -- which
    is what a suspended toolbar leaves behind.
    """

    def __init__(self, original: TextIO, lock: "threading.RLock") -> None:
        """Wrap a terminal stream while preserving its ordinary file attributes."""
        self.original = original
        self.proxy: StdoutProxy | None = None
        self.serializer: SerializedTerminalWriter | None = None
        # Shared with the toolbar so a write from another thread cannot land on a proxy
        # that is being closed. Such a write is accepted by the dead proxy and discarded.
        self._lock = lock
        self.buffer = _ToolbarBuffer(self)

    def write(self, data: str) -> int:
        """Write above the toolbar, or directly while the toolbar is suspended."""
        with self._lock:
            serializer = self.serializer
            if serializer is None:
                return (self.proxy or self.original).write(data)
        # Chosen and performed in one acquisition, or performed after a single one. Deciding
        # under the lock, releasing it, and then taking it again to act would let the
        # destination change in between -- a serializer installed in that gap would be
        # skipped, and its write would reach the terminal outside any transaction.
        #
        # The serializer runs after the release because it takes the terminal lock, which is
        # the last lock in the output path: carrying a routing lock into it is the deadlock
        # the ordering rule exists to prevent.
        return serializer.write(data)

    def flush(self) -> None:
        """Flush the currently active output stream."""
        with self._lock:
            serializer = self.serializer
            if serializer is None:
                (self.proxy or self.original).flush()
                return
        serializer.flush()

    def __getattr__(self, name: str) -> Any:
        """Delegate file attributes to the original terminal stream."""
        return getattr(self.original, name)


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

    def __init__(self, cmd: "Cmd") -> None:
        """Configure a command display using the main prompt's terminal and settings."""
        self.cmd = cmd
        self._stack: contextlib.ExitStack | None = None
        self._keys: list[KeyPress] = []
        self._error: BaseException | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._streams: list[ToolbarStream] = []
        self._proxy: StdoutProxy | None = None
        self._serialized = False
        self._lock = threading.RLock()
        self._pausing = False
        # The app session the display runs in, captured once it is entered. Output routed for
        # the legacy fallback is built against it, so a fallback scheduled onto the loop from a
        # context that never entered the session does not fall back to creating a new output --
        # which, on a Windows runner with no real console, raises.
        self._app_session: Any = None
        # Whether the built-in pager is on screen, and whether a reservation abandoned while it
        # was owe a legacy fallback once it closes. Both are read on the display's loop.
        self._paging = False
        self._legacy_fallback_pending = False
        # Set once the display has stopped after an error. It is reported once and not
        # restarted, so a callback which keeps failing cannot repeat that at every pause.
        self._failed = False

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

        self._bindings = bindings
        self._suspend_binding = suspend

    @staticmethod
    def _suspend_to_background(suspend_group: bool = True) -> None:
        """Suspend like upstream's ``Application.suspend_to_background()``, from any thread."""
        run_in_terminal(functools.partial(suspend_process_group, suspend_group))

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
                    wrapper = ToolbarStream(stream, self._lock)
                    self._streams.append(wrapper)
                    setattr(obj, name, cast(TextIO, wrapper))
                    stack.callback(self._restore_stream, obj, name, wrapper)
            self._resume()
        except BaseException:
            # A cleanup that cannot finish is reported by the state it leaves behind -- the
            # display is disabled for the session either way -- and the failure that brought
            # us here is the one worth propagating.
            with contextlib.suppress(Exception):
                self.stop()
            raise

    @staticmethod
    def _restore_stream(obj: Any, name: str, stream: ToolbarStream) -> None:
        if getattr(obj, name) is stream:
            setattr(obj, name, stream.original)

    def _watch_for_resizes(self, stack: contextlib.ExitStack) -> None:
        """Have the display hear of a resize at once, for as long as it holds a reservation.

        A terminal sets its scroll region back to the whole screen when it is resized. From
        then until the region is installed again, a line of command output written on the last
        row above the toolbar moves on to the toolbar's row, and the next is written over it.
        prompt-toolkit only looks at the size of the terminal twice a second from a thread
        other than the main one, which is where the display runs. The signal comes to the
        main thread, where the command is, and is passed on from there.

        :param stack: what is undone when the display stops
        """
        sigwinch = getattr(signal, "SIGWINCH", None)
        if sigwinch is None or threading.current_thread() is not threading.main_thread():
            return
        previous = signal.getsignal(sigwinch)
        if previous is None:
            # Installed by something other than Python, which could not be put back.
            return

        def resized(signum: int, frame: Any) -> None:
            # Rendering is where the bridge looks at the size, and asking for it is safe from
            # a signal handler. This runs in the middle of whatever the command is doing, so
            # a loop which has just closed must not become the command's exception.
            with contextlib.suppress(RuntimeError):
                self.app.invalidate()
            if callable(previous):
                previous(signum, frame)

        def restore() -> None:
            if threading.current_thread() is threading.main_thread() and signal.getsignal(sigwinch) is resized:
                signal.signal(sigwinch, previous)

        signal.signal(sigwinch, resized)
        stack.callback(restore)

    def _resume(self) -> None:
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
        for name, value in (("key_bindings", self._bindings), ("erase_when_done", erase_when_done)):
            stack.callback(setattr, self.app, name, getattr(self.app, name))
            setattr(self.app, name, value)
        self.app.after_render += self._display_started
        stack.callback(self.app.after_render.remove_handler, self._display_started)
        if bridge is not None:
            # Set before the worker's first frame, including after a guest handoff.
            # Recovery at that frame must restore command modes without homing its cursor.
            bridge.set_render_suppressed(True)
            # In reserved mode a frame can be skipped, and the after-render event is withheld
            # for those because nothing reached the terminal. Readiness is a different
            # question -- the display is up either way -- so it hangs on the attempt instead.
            bridge.set_render_attempted_handler(self._display_started_without_app)
            stack.callback(bridge.set_render_attempted_handler, None)
            self._watch_for_resizes(stack)
        context = contextvars.copy_context()

        def run() -> None:
            try:
                self.app.run(pre_run=self._handle_loop_errors, handle_sigint=False, set_exception_handler=False)
            except EOFError:
                pass
            except BaseException as exc:  # noqa: BLE001
                # Propagate startup/render failures to the command thread. Stopping after an
                # error in the loop draws a last frame, and a failure there is only a
                # consequence of the error already recorded.
                if self._error is None:
                    self._error = exc
            finally:
                self._ready.set()
                self._app_exited()

        self._thread = threading.Thread(target=context.run, args=(run,), name="cmd2-toolbar", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=_STARTUP_TIMEOUT):
            # Bounded so a display that never reports itself started fails here instead of
            # holding the command thread forever. The toolbar is cosmetic; a command waiting
            # indefinitely on one is not a trade anyone would choose.
            raise TimeoutError(f"the bottom toolbar did not start within {_STARTUP_TIMEOUT} seconds")
        if self._error is not None:
            raise self._error
        if self._install_serializers():
            return
        self._install_legacy_proxy()

    def _install_legacy_proxy(self) -> None:
        """Route output through the native toolbar's erase-and-redraw proxy."""
        # Built with the display's session active. The proxy resolves its output from the
        # current app session; a fallback can be scheduled onto the loop from a context that
        # never entered that session, where the proxy would otherwise create a fresh output
        # and, on a console-less Windows runner, raise.
        token = _current_app_session.set(self._app_session) if self._app_session is not None else None
        try:
            proxy = _ContextStdoutProxy(self._toolbar_rows)
        finally:
            if token is not None:
                _current_app_session.reset(token)
        with self._lock:
            if self._proxy is not None:
                proxy.close()
                return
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
        if self._paging:
            # The pager is on screen. Installing the erase-and-redraw proxy or resetting the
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
        with self._lock:
            self._serialized = True
            for stream in self._streams:
                stream.serializer = SerializedTerminalWriter(
                    stream.original, reserved.lock, reserved.bridge, output=reserved.display.terminal.output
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

        self._set_render_suppressed(False)
        with self._lock:
            # Leave self._proxy set so that the next _pause() still drains and closes
            # it. With the display gone, its worker writes to the terminal directly.
            started = self._proxy is not None or self._serialized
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
        try:
            try:
                # Hold off other threads while the proxy drains so their output is never
                # handed to a proxy whose worker has already stopped. Writes that arrive
                # after this go straight to the terminal, still in order.
                with self._lock:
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
                if self.app.is_running and self.app.loop is not None:
                    self.app.loop.call_soon_threadsafe(self._exit)
                if self._thread is not None:
                    # Bounded, so a render callback blocked inside the display cannot hold the
                    # thread that is tearing it down.
                    self._thread.join(timeout=_SHUTDOWN_TIMEOUT)
                    if self.thread_is_alive:
                        self._abandon_stuck_display()
                self._finish_pause()
        finally:
            self._pausing = False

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
        try:
            for stream in self._streams:
                stream.buffer.finish()
            self._pause()
        finally:
            if self._stack is not None:
                self._stack.close()
                self._stack = None

    @property
    def thread_is_alive(self) -> bool:
        """Whether the display's thread is still running."""
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_active(self) -> bool:
        """Whether the display currently owns the terminal."""
        return (self._proxy is not None or self._serialized) and self.app.is_running

    def _call_in_ui(self, func: Callable[[], _R]) -> _R:
        """Change UI state on its event loop, propagating failures to the command."""
        result: Future[_R] = Future()

        def call() -> None:
            try:
                value = func()
            except BaseException as exc:  # noqa: BLE001
                result.set_exception(exc)
            else:
                result.set_result(value)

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
        while True:
            try:
                value = result.result(timeout=0.1)
            except FutureTimeoutError:
                if result.done():
                    # The callback finished while this poll was expiring, or raised a
                    # TimeoutError of its own -- indistinguishable here, because
                    # concurrent.futures.TimeoutError is TimeoutError on Python 3.11+.
                    # Ask the future for its outcome rather than re-raising this poll's
                    # timeout, which would report a failure for a call that succeeded.
                    return result.result()
                self._check_running()
            else:
                return value

    def _check_running(self) -> None:
        if not self.thread_is_alive:
            if self._error is not None:
                raise self._error
            raise EOFError

    def pager_columns(self) -> int:
        """Return how many columns of a line page() shows on a row, which is the width to render text for it at."""
        return text_columns(self.app.output.get_size().columns)

    def page(self, text: str, *, chop: bool) -> bool:
        """Show a pager above the same toolbar without starting another input reader.

        :param text: what to show, rendered for a terminal of pager_columns() columns
        :param chop: True to cut lines off at the edge of the screen, False to wrap them
        :return: False if the display has stopped after an error, or stops after one while the pager is
                 open, or stops because the terminal's input ended before the pager opened, which leaves the
                 text to be shown some other way; True otherwise
        """
        try:
            self._page(text, chop=chop)
        except (EOFError, _NotRunningError):
            # The terminal's input ended before the pager opened, which ends the display as an ordinary shutdown
            # and not as a failure for the command to hear about. That can be before the pager was asked for, while
            # the command was rendering the text, which leaves no display to ask. The text has not been shown.
            return False
        except BaseException as exc:
            if exc is not self._error:
                raise
            # The display stopped after an error of its own, such as one from the toolbar's callback, and has
            # reported it. The command carries on without a toolbar, and so without the pager it draws. That
            # can be before the pager opens: the text was rendered since the toolbar was found running.
            thread = self._thread
            if thread is not None:
                # An error met while the toolbar was measured for the pager ends the display, which takes
                # a moment more. The terminal is the command's once it has, to show the text some other way.
                thread.join(timeout=_SHUTDOWN_TIMEOUT)
            return False
        return True

    def _page(self, text: str, *, chop: bool) -> None:
        """Write the text if it fits on the screen, and show it in a pager until that is closed if not."""
        size = self.app.output.get_size()

        def measure_toolbar() -> int:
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
        reserved = self.cmd.reserved_toolbar
        available_rows = size.rows if reserved is not None and reserved.is_active else max(0, size.rows - toolbar_height)
        if output_fits(text, size.columns, available_rows, chop=chop):
            # The pager draws styles without writing their escape sequences, which a legacy console shows
            # as text. This is not drawn by the pager. Nor does it leave out any other sequence, as the pager does.
            self.cmd.stdout.write(writable(text, styled=not is_legacy_console(self.app.output)))
            self.cmd.stdout.flush()
            return

        bridge = self._reserved_bridge()
        if bridge is not None:
            # The pager's first erase deletes whole lines from the cursor's row, before it
            # switches to its own screen. Move past a line of command output still in
            # progress there, as before a nested prompt, or that line is deleted with them.
            bridge.finish_command_output()

        pager = Pager(text, chop=chop)
        # The pager ignores a key it has no use for without waiting to see what follows it. A binding
        # which waited would never be reached.
        pager.bindings.add(
            "c-z",
            filter=Condition(lambda: suspend_to_background_supported() and to_filter(self.cmd.main_session.enable_suspend)()),
            eager=True,
        )(self._suspend_binding)
        layout = Layout(HSplit([pager.container, self.toolbar]), focused_element=pager.text)
        previous = (self.app.key_bindings, self.app.editing_mode, self.app.full_screen)
        entered = False
        restored = False
        close_error: BaseException | None = None
        # Open for as long as the pager has a screen of its own to draw on and erase, and the reserved rows.
        handoff = contextlib.ExitStack()

        def restore() -> None:
            """Give the application back to the display, whichever thread is doing it.

            Plain attribute assignments, so this is safe from the display's loop and from the
            command thread alike. The layout is not restored from a saved copy: the display's
            layout can change while the pager is open, and the accessor applies the current one.
            """
            nonlocal restored
            restored = True
            self._paging = False
            self._apply_display_layout()
            self.app.key_bindings, self.app.editing_mode, self.app.full_screen = previous
            self.app.renderer.full_screen = self.app.full_screen
            self._forget_merged_bindings()
            # Even a failed erase or cursor request must return ownership of unfinished
            # lines to the command. This also runs when the display's loop has stopped.
            self._set_render_suppressed(True)

        def enter() -> None:
            nonlocal entered
            entered = True
            self._paging = True
            # The pager has a full screen of its own to draw, so the render suppression that
            # keeps ordinary command frames from touching the terminal has to come off for the
            # duration -- otherwise the pager swaps in its layout and nothing is ever painted.
            self._set_render_suppressed(False)
            self.app.renderer.erase()
            if reserved is not None:
                # The very first pager layout must see the physical size. Releasing from
                # enter_alternate_screen during replay is too late: that frame was measured.
                handoff.enter_context(reserved.suspended(defer_band_clear=True))
            handoff.enter_context(erasing_from_the_second_column(self.app.renderer))
            handoff.enter_context(moving_down_without_line_breaks(self.app.renderer))
            self.app.layout = layout
            self.app.key_bindings = pager.bindings
            self.app.editing_mode = EditingMode.EMACS
            self.app.full_screen = self.app.renderer.full_screen = True
            self.app.invalidate()

        def leave() -> None:
            nonlocal entered
            if not entered:
                return
            entered = False
            try:
                self.app.renderer.erase()
            except BaseException:
                # An erase can fail before quitting the alternate screen. Complete upstream's
                # mode/buffer cleanup before returning the main-screen reservation; never
                # retry the erase itself, which may already have changed visible output.
                with contextlib.suppress(Exception):
                    transaction = (
                        reserved.lock.transaction("pager cleanup") if reserved is not None else contextlib.nullcontext()
                    )
                    with transaction:
                        self.app.renderer.reset()
                raise
            finally:
                restore()
                handoff.__exit__(*sys.exc_info())
            self.app.renderer.request_absolute_cursor_position()
            self.app.invalidate()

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
                pager.closed.set()

        pager.on_close = close

        try:
            self._call_in_ui(enter)
            try:
                while not pager.closed.wait(0.1):
                    self._check_running()
            except EOFError:
                # The terminal's input ended while the pager was open, which ends the display as an ordinary
                # shutdown. Nothing more can be read of the text, so the pager is as good as closed, and the
                # command carries on as it does when that happens while no pager is open.
                pass
            if close_error is not None:
                raise close_error
        finally:
            try:
                self._call_in_ui_unless_stopped(leave)
            finally:
                # Restored here if the exit never ran: the display had already shut down (its
                # shutdown reset the renderer itself), or the display died between the check
                # and the callback, or the exit raised before restoring. Left as the pager's,
                # the full-screen flag and editing mode would carry into the next prompt.
                if not restored:
                    restore()
                handoff.__exit__(*sys.exc_info())
        # A reservation abandoned while the pager was open deferred its legacy fallback until
        # the pager closed; now that it has, on the main screen, finish it.
        if self._legacy_fallback_pending:
            self._call_in_ui_unless_stopped(self._restore_legacy_display)

    def _call_in_ui_unless_stopped(self, func: Callable[[], None]) -> None:
        """Change UI state once a pager has been closed, if the display is still running.

        The display can stop before it is asked, or before it answers. That is no failure to
        page what a reader has closed the pager on, and the output is not to be shown again.
        """
        if not self.thread_is_alive:
            return
        try:
            self._call_in_ui(func)
        except BaseException:
            if self.app.loop is not None and self.thread_is_alive:
                raise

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
    def suspend(self) -> Generator[None]:
        """Temporarily restore ordinary terminal access, including nested suspensions.

        Whether output is proxied or serialized, what has to stop is the display: its renderer
        draws and its input reader reads, and a guest given the terminal alongside either of
        them is sharing it rather than owning it.
        """
        if self._proxy is None and not self._serialized:
            yield
            return
        with self.cmd.sigint_protection:
            self._pause()
        try:
            yield
        finally:
            with self.cmd.sigint_protection:
                try:
                    self._resume()
                except Exception as exc:  # noqa: BLE001
                    # The toolbar is cosmetic. A display that cannot come back must not fail
                    # the command which paused it, nor escape cmdloop() from command
                    # finalization. The command carries on without one, and stop() still
                    # returns the borrowed application to the main prompt.
                    self._report_failure(exc)
