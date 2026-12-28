"""The terminal transaction lock and the rules that keep it deadlock-free.

Every byte cmd2 sends to the terminal -- a renderer frame replayed by the bridge, a toolbar
paint, a managed write, a margin change -- is emitted inside one *terminal transaction*.
Serializing individual output methods is not enough: a paint that lands between a renderer's
cursor move and its text write puts the text somewhere other than where the renderer meant
it, and both calls were individually locked.

:class:`TerminalLock` is the last lock in the output path. Two rules make "last" true.

**No other lock is taken while holding it.** A thread which has the terminal would wait for
one whose owner may be waiting for the terminal. Nothing checks this rule. The streams keep to
it by giving up the lock they choose a destination under before they write, as
:meth:`cmd2.command_toolbar.ToolbarStream.write` says.

**Nothing that can wait may run while holding it.** No application callback, no proxy drain,
no future or event or queue wait, no join, no sleep. The toolbar's operations which lead to
an application's code call :func:`assert_no_terminal_transaction` before they begin; a
violation that is found after the wait has begun protects nothing.

The unavoidable exception is leaf I/O. ``write()``, ``flush()`` and native console calls can
block on the operating system, and they belong inside the boundary precisely because they are
the emission. Isolating them behind the physical backend keeps them from calling back into
cmd2; it does not make them non-blocking, and this module claims no such thing.

The guard is per-thread and always on. Its cost is a thread-local attribute read, which is
cheaper than the class of bug it catches is to diagnose from a hung terminal.
"""

import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol


class TerminalTransactionViolationError(RuntimeError):
    """Raised when something which can wait would run inside a terminal transaction.

    This is deliberately an error rather than a warning. The operations it guards deadlock or
    corrupt the display when they are allowed through, and both failures are far harder to
    attribute after the fact than an exception at the call site.
    """


class _Lock(Protocol):
    """The subset of a lock this module uses, so tests can supply a non-blocking double."""

    def acquire(self, *args: Any, **kwargs: Any) -> bool:
        """Take the lock."""
        ...  # pragma: no cover

    def release(self) -> None:
        """Give the lock back."""
        ...  # pragma: no cover


@dataclass(frozen=True)
class TransactionState:
    """What the debug guard records about the transaction a thread is inside."""

    #: What the transaction is for, for diagnostics: ``"paint"``, ``"commit"``, and so on.
    kind: str

    #: How many nested emission helpers are sharing this transaction.
    depth: int

    #: The thread that owns it. A transaction is never visible to another thread.
    thread_id: int

    #: The geometry generation the transaction validated against, where it has one.
    generation: int | None = None


class _GuardState(threading.local):
    """Per-thread record of the transaction this thread is inside."""

    def __init__(self) -> None:
        self.transaction: TransactionState | None = None


_state = _GuardState()


def assert_no_terminal_transaction(operation: str) -> None:
    """Refuse an operation that must not run inside a terminal transaction.

    Call this *before* every blocking helper, callback dispatch, proxy drain or close, and
    join that cmd2 owns -- not after, and not inside the primitive.

    :param operation: what was about to happen, named for the error message
    :raises TerminalTransactionViolationError: if this thread is inside a transaction
    """
    active = _state.transaction
    if active is not None:
        raise TerminalTransactionViolationError(
            f"{operation} is not allowed inside the {active.kind} terminal transaction "
            f"(depth {active.depth}); release the terminal lock first"
        )


class TerminalLock:
    """The final lock in the output path.

    Re-entrant on one thread so that an emission helper may call another, but a nested
    transaction joins the outer one rather than starting its own -- the outer transaction's
    kind and generation are what a violation message should name, because the outer one is
    what validated against the terminal.
    """

    def __init__(self, lock: _Lock | None = None) -> None:
        """Build a terminal lock.

        :param lock: the lock to serialize on; a fresh :class:`threading.RLock` by default
        """
        self._lock: _Lock = lock if lock is not None else threading.RLock()

    @property
    def active(self) -> bool:
        """Whether this thread is currently inside a terminal transaction."""
        return _state.transaction is not None

    @contextmanager
    def transaction(self, kind: str, generation: int | None = None) -> Generator[TransactionState]:
        """Hold the terminal for the duration of one transaction.

        :param kind: what the transaction is for, for diagnostics
        :param generation: the geometry generation it was validated against, if any
        :return: a context manager yielding the transaction state
        """
        active = _state.transaction
        if active is not None:
            nested = TransactionState(
                kind=active.kind,
                depth=active.depth + 1,
                thread_id=active.thread_id,
                generation=active.generation,
            )
            _state.transaction = nested
            try:
                yield nested
            finally:
                _state.transaction = active
            return

        self._lock.acquire()
        state = TransactionState(kind=kind, depth=1, thread_id=threading.get_ident(), generation=generation)
        _state.transaction = state
        try:
            yield state
        finally:
            _state.transaction = None
            self._lock.release()
