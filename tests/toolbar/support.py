"""Helpers which more than one test module for the reserved toolbar uses.

What only one module uses stays in that module, including each module's own ``Harness``: those
build different things under the same name.
"""

import io
import threading
from collections.abc import Callable
from typing import Any

from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.shortcuts import PromptSession

import cmd2
from cmd2.toolbar import terminal_transaction, toolbar_painter

#: What this platform is sent for a space in the last column of the toolbar's last row.
LAST_BLANK = toolbar_painter._LAST_BLANK


def current_transaction() -> terminal_transaction.TransactionState | None:
    """Tell which terminal transaction this thread is inside, if any."""
    return terminal_transaction._state.transaction


class ContendedLock:
    """A real reentrant lock that reports a competing acquisition without a sleep."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.contended = threading.Event()

    def acquire(self) -> bool:
        if self._lock.acquire(blocking=False):
            return True
        self.contended.set()
        assert self._lock.acquire(timeout=5), "owner never released the lock"
        return True

    def release(self) -> None:
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()


def make_output(rows: int = 24, cols: int = 80) -> tuple[Vt100_Output, io.StringIO]:
    """Build a real Vt100_Output over a string buffer, with a settable size."""
    stream = io.StringIO()
    size = Size(rows=rows, columns=cols)
    output = Vt100_Output(stream, lambda: size)
    return output, stream


class Screen:
    """A resizable terminal size, settable between activations.

    Deliberately not a Vt100_Output subclass. Backend capability is decided by exact class
    identity, so a subclass would be treated as an unqualified backend and never reserve --
    which is the intended posture, and would make these tests pass for the wrong reason.
    """

    def __init__(self, rows: int, columns: int) -> None:
        self.rows = rows
        self.columns = columns

    def size(self) -> Size:
        return Size(rows=self.rows, columns=self.columns)


class TtyStringIO(io.StringIO):
    """A stream that claims to be a terminal, as the backend requires.

    Given somewhere to send a reply, it also answers cursor requests: see ``write``.
    """

    reply: Callable[[str], None] | None = None

    def write(self, data: str) -> int:
        """Answer each cursor request through the real input reader, when there is one.

        The tests which drive a whole application use a fixed prompt origin; screen geometry is
        tested separately. Leaving requests unanswered makes every shutdown wait a second.
        """
        written = super().write(data)
        if self.reply is not None:
            for _ in range(data.count("\x1b[6n")):
                self.reply("\x1b[1;1R")
        return written

    def isatty(self) -> bool:
        return True


def serialize_pipe_input(pipe: Any) -> None:
    """Let one thread at a time use a pipe input.

    On Windows a pipe input parses what it is sent in the sender's thread, with a generator,
    and prompt-toolkit reads and flushes that same parser from the display's event loop. A
    test sends keys from its own thread while the terminal it emulates answers a cursor
    request on the display's thread. Under free threading two of those met in the parser, and
    the second raised ``ValueError: generator already executing``.

    Reading is serialized as well. read_keys() takes the keys and then clears the pipe's event,
    so a key sent between those two steps would wait there until the next one arrived.

    A POSIX pipe input only writes to an OS pipe, where this changes nothing.
    """
    lock = threading.RLock()  # Reentrant because send_bytes() calls send_text() on Windows

    def serialized(method: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            with lock:
                return method(*args, **kwargs)

        return call

    for name in ("send_text", "send_bytes", "read_keys", "flush_keys"):
        setattr(pipe, name, serialized(getattr(pipe, name)))


class ApplicationHarness:
    """A cmd2 application whose main session renders to a terminal the test can read."""

    def __init__(self, mode: str = "reserved", rows: int = 24, toolbar: Any = "STATUS", lines: int = 1) -> None:
        self.stream = TtyStringIO()
        self.size = Size(rows=rows, columns=80)
        self.backend = Vt100_Output(self.stream, lambda: self.size)
        self._pipe = create_pipe_input()
        self.pipe = self._pipe.__enter__()
        # Before anything takes a reference to one of the pipe's methods
        serialize_pipe_input(self.pipe)
        self.stream.reply = self.pipe.send_text
        # Bind the ambient app session to this terminal. Without it, prompt-toolkit builds a
        # real one on demand -- patch_stdout() in _read_raw_input() does -- and on Windows that
        # means asking for a console the CI runner does not have.
        self._session_context = create_app_session(input=self.pipe, output=self.backend)
        self._session_context.__enter__()
        self.app = cmd2.Cmd(allow_cli_args=False, bottom_toolbar_mode=mode, bottom_toolbar_reserved_lines=lines)
        # The command's output and the toolbar's paints share one terminal, as they do in
        # life: the stream cmd2 writes to is the stream the backend renders to.
        self.app.stdout = self.stream
        self.app.main_session = PromptSession(input=self.pipe, output=self.backend, bottom_toolbar=toolbar)
        self.clear()

    def close(self) -> None:
        """Release the app session and the pipe input."""
        self._session_context.__exit__(None, None, None)
        self._pipe.__exit__(None, None, None)

    def clear(self) -> None:
        """Discard everything written so far."""
        self.stream.truncate(0)
        self.stream.seek(0)

    def written(self) -> str:
        """Everything written since the last clear."""
        return self.stream.getvalue()
