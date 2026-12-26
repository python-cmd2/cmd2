"""Tests for the terminal transaction lock and its wait contract."""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from cmd2.toolbar.terminal_transaction import (
    TerminalLock,
    TerminalTransactionViolationError,
    assert_no_terminal_transaction,
)

from .support import ContendedLock, current_transaction


class TestTransactionState:
    def test_no_transaction_is_active_by_default(self) -> None:
        assert current_transaction() is None

    def test_a_transaction_reports_its_kind_generation_and_thread(self) -> None:
        lock = TerminalLock()
        with lock.transaction("paint", generation=7):
            state = current_transaction()
            assert state is not None
            assert state.kind == "paint"
            assert state.generation == 7
            assert state.depth == 1
            assert state.thread_id == threading.get_ident()

    def test_the_transaction_is_gone_after_the_block(self) -> None:
        lock = TerminalLock()
        with lock.transaction("paint"):
            pass
        assert current_transaction() is None

    def test_the_transaction_is_released_when_the_body_raises(self) -> None:
        lock = TerminalLock()
        with pytest.raises(ZeroDivisionError), lock.transaction("paint"):
            raise ZeroDivisionError
        assert current_transaction() is None

    def test_same_thread_nesting_reuses_the_transaction(self) -> None:
        """An emission helper called from inside another one shares one transaction."""
        lock = TerminalLock()
        with lock.transaction("commit", generation=3):
            with lock.transaction("write"):
                state = current_transaction()
                assert state is not None
                assert state.depth == 2
                # The outer transaction keeps its identity; a nested helper does not
                # relabel the transaction it joined.
                assert state.kind == "commit"
                assert state.generation == 3
            outer = current_transaction()
            assert outer is not None
            assert outer.depth == 1

    def test_another_thread_sees_no_transaction_of_its_own(self) -> None:
        """The guard is per-thread: it must not report one thread's transaction to another."""
        lock = TerminalLock()
        seen: list[Any] = []
        with lock.transaction("paint"):
            worker = threading.Thread(target=lambda: seen.append(current_transaction()))
            worker.start()
            worker.join()
        assert seen == [None]


class TestWaitContract:
    def test_assert_no_terminal_transaction_names_the_operation(self) -> None:
        lock = TerminalLock()
        with lock.transaction("paint"), pytest.raises(TerminalTransactionViolationError, match="draining the stdout proxy"):
            assert_no_terminal_transaction("draining the stdout proxy")

    def test_assert_no_terminal_transaction_passes_when_released(self) -> None:
        assert_no_terminal_transaction("draining the stdout proxy")


class TestSerialization:
    def test_two_threads_never_hold_the_terminal_at_once(self) -> None:
        """A contender must wait until the owning transaction finishes."""
        observed = ContendedLock()
        terminal = TerminalLock(lock=observed)
        order = []

        def emit() -> None:
            with terminal.transaction("paint"):
                order.append("contender")

        with ThreadPoolExecutor(max_workers=1) as pool:
            with terminal.transaction("owner"):
                pending = pool.submit(emit)
                assert observed.contended.wait(5), "contender bypassed the terminal lock"
                assert order == []
                assert not pending.done()
                order.append("owner")
            pending.result(timeout=5)
        assert order == ["owner", "contender"]


class TestDiagnostics:
    def test_the_terminal_lock_reports_whether_this_thread_holds_it(self) -> None:
        terminal = TerminalLock()
        assert terminal.active is False
        with terminal.transaction("paint"):
            assert terminal.active is True
        assert terminal.active is False
