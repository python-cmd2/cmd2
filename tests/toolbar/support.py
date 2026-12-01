"""Helpers which more than one test module for the reserved toolbar uses.

What only one module uses stays in that module, including each module's own ``Harness``: those
build different things under the same name.
"""

import threading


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
