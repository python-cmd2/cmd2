"""Tests for writing command output to a reserved terminal.

The rule this module exists to keep is an ordering one: a command's output and the toolbar's
paint reach the terminal one after the other, never interleaved, and the bridge learns that
output happened *inside* the same transaction that emitted it. Told afterwards, it would be
told about a terminal that had already changed again.
"""

import io
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Self

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from cmd2.command_toolbar import SigintHold, ToolbarStream
from cmd2.toolbar.managed_output import OutputHold, SerializedTerminalWriter
from cmd2.toolbar.terminal_transaction import TerminalLock

from .support import ContendedLock, current_transaction


class RecordingBridge:
    """A stand-in for the bridge, recording when it was told and by whom."""

    def __init__(self) -> None:
        self.notes: list[Any] = []
        self.anchors: list[int | None] = []

    def note_managed_write(self, prompt_anchor: int | None = None, *, data: str | None = None) -> None:
        self.notes.append(current_transaction())
        self.anchors.append(prompt_anchor)


class RecordingStream(io.StringIO):
    """A terminal stream that records the transaction each write and flush ran in."""

    def __init__(self) -> None:
        super().__init__()
        self.transactions: list[Any] = []
        self.flushes = 0

    def write(self, text: str) -> int:
        self.transactions.append(current_transaction())
        return super().write(text)

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


def make(bridge: RecordingBridge | None = None) -> tuple[SerializedTerminalWriter, RecordingStream, TerminalLock]:
    """Build a writer over a recording stream."""
    stream = RecordingStream()
    lock = TerminalLock()
    return SerializedTerminalWriter(stream, lock, bridge), stream, lock


class TestWriting:
    def test_output_reaches_the_stream(self) -> None:
        writer, stream, _lock = make()
        writer.write("hello\n")
        assert stream.getvalue() == "hello\n"

    def test_the_count_of_characters_written_is_returned(self) -> None:
        writer, _stream, _lock = make()
        assert writer.write("hello") == 5

    def test_every_write_is_flushed(self) -> None:
        """The toolbar paints after this; unflushed output would appear after the paint."""
        writer, stream, _lock = make()
        writer.write("hello")
        assert stream.flushes >= 1

    def test_the_write_happens_inside_a_terminal_transaction(self) -> None:
        writer, stream, _lock = make()
        writer.write("hello")
        assert stream.transactions
        assert all(state is not None for state in stream.transactions)

    def test_an_empty_write_still_takes_the_terminal(self) -> None:
        """Ordering is about the sequence of transactions, not about how much was written."""
        writer, stream, _lock = make()
        assert writer.write("") == 0
        assert stream.flushes >= 1

    def test_flushing_takes_the_terminal(self) -> None:
        writer, stream, _lock = make()
        writer.flush()
        assert stream.flushes >= 1

    def test_the_stream_is_reachable(self) -> None:
        writer, stream, _lock = make()
        assert writer.stream is stream

    def test_file_attributes_come_from_the_stream(self) -> None:
        """Callers ask streams whether they are a terminal, and what their encoding is."""
        writer, stream, _lock = make()
        assert writer.readable() == stream.readable()


class TestBackendWriting:
    @pytest.mark.parametrize("fail_flush", [False, True])
    def test_outer_backend_flush_owns_vt_mode_inside_the_transaction(self, fail_flush) -> None:
        """Model Windows' outer backend on every platform: its inner VT writer alone does
        not enable console processing, and restoration must also happen on failure."""
        mode = 0
        observed = []

        class Console(RecordingStream):
            def write(self, text: str) -> int:
                observed.append((mode, current_transaction()))
                return super().write(text)

            def flush(self) -> None:
                super().flush()
                if fail_flush:
                    raise RuntimeError("console flush failed")

        console = Console()

        class WindowsLikeOutput(DummyOutput):
            def __init__(self) -> None:
                self.vt100_output = Vt100_Output(console, lambda: Size(24, 80))

            def write_raw(self, data: str) -> None:
                self.vt100_output.write_raw(data)

            def enable_autowrap(self) -> None:
                self.vt100_output.enable_autowrap()

            def flush(self) -> None:
                nonlocal mode
                original_mode = mode
                mode = 4
                try:
                    self.vt100_output.flush()
                finally:
                    mode = original_mode

        bridge = RecordingBridge()
        writer = SerializedTerminalWriter(console, TerminalLock(), bridge, output=WindowsLikeOutput())
        data = "\x1b[31mred\x1b[0m\n"
        if fail_flush:
            with pytest.raises(RuntimeError, match="console flush failed"):
                writer.write(data)
        else:
            assert writer.write(data) == len(data)
            writer.flush()
        assert console.getvalue() == "\x1b[?7h" + data
        assert mode == 0
        assert observed
        assert all(enabled == 4 and transaction is not None for enabled, transaction in observed)
        assert len(bridge.notes) == 1
        assert bridge.notes[0] is not None

    def test_autowrap_is_turned_on_before_each_write_to_a_backend_whose_flush_resets_it(self) -> None:
        """Windows' backend sets a console mode at each flush in which a row does not wrap.

        Written without autowrap, a line wider than the terminal loses everything past the
        last column: each character there is written over the one before it.
        """
        stream = RecordingStream()

        class WindowsLikeOutput(DummyOutput):
            def __init__(self) -> None:
                self.vt100_output = Vt100_Output(stream, lambda: Size(24, 80))

            def write_raw(self, data: str) -> None:
                self.vt100_output.write_raw(data)

            def enable_autowrap(self) -> None:
                self.vt100_output.enable_autowrap()

            def flush(self) -> None:
                self.vt100_output.flush()

        writer = SerializedTerminalWriter(stream, TerminalLock(), output=WindowsLikeOutput())
        writer.write("first\n")
        writer.write("second\n")
        assert stream.getvalue() == "\x1b[?7hfirst\n\x1b[?7hsecond\n"

    @pytest.mark.parametrize("data", [5, b"bytes", None])
    @pytest.mark.parametrize("held", [False, True])
    def test_only_text_is_taken(self, data, held) -> None:
        """The backend would keep anything else in its buffer, and fail at each flush from then on."""
        stream = RecordingStream()
        bridge = RecordingBridge()
        lock = TerminalLock()
        hold = OutputHold(lock)
        writer = SerializedTerminalWriter(stream, lock, bridge, output=Vt100_Output(stream, lambda: Size(24, 80)), hold=hold)
        if held:
            hold.start()
        with pytest.raises(TypeError, match="must be str"):
            writer.write(data)
        assert not bridge.notes
        writer.write("text\n")
        hold.release()
        assert stream.getvalue() == "text\n"

    def test_a_backend_which_keeps_its_modes_is_sent_only_the_output(self) -> None:
        """A VT terminal keeps autowrap as it was left, so nothing is added to what it is sent."""
        stream = RecordingStream()
        writer = SerializedTerminalWriter(stream, TerminalLock(), output=Vt100_Output(stream, lambda: Size(24, 80)))
        writer.write("first\n")
        writer.write("second\n")
        assert stream.getvalue() == "first\nsecond\n"


class TestInvalidationContract:
    def test_the_bridge_is_told_inside_the_emitting_transaction(self) -> None:
        """Told afterwards, it would be told about a terminal that has changed again."""
        bridge = RecordingBridge()
        writer, _stream, _lock = make(bridge)
        writer.write("hello\n")
        assert len(bridge.notes) == 1
        assert bridge.notes[0] is not None

    def test_the_prompt_origin_is_not_claimed(self) -> None:
        """The output moved the cursor and may have scrolled; where it ended is not known."""
        bridge = RecordingBridge()
        writer, _stream, _lock = make(bridge)
        writer.write("hello\n")
        assert bridge.anchors == [None]

    def test_a_flush_alone_does_not_claim_output_happened(self) -> None:
        bridge = RecordingBridge()
        writer, _stream, _lock = make(bridge)
        writer.flush()
        assert bridge.notes == []

    def test_a_writer_without_a_bridge_still_writes(self) -> None:
        """Output outside a reserved session has nothing to invalidate."""
        writer, stream, _lock = make()
        writer.write("hello")
        assert stream.getvalue() == "hello"

    def test_the_bridge_can_be_attached_later(self) -> None:
        """The streams outlive any one reservation; the bridge does not."""
        writer, _stream, _lock = make()
        bridge = RecordingBridge()
        writer.bridge = bridge
        writer.write("hello")
        assert len(bridge.notes) == 1


class TestOrdering:
    def test_a_write_and_a_paint_do_not_interleave(self) -> None:
        """A managed write cannot reach the stream while a paint owns the terminal."""
        observed = ContendedLock()
        lock = TerminalLock(lock=observed)
        stream = RecordingStream()
        writer = SerializedTerminalWriter(stream, lock, None)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with lock.transaction("paint"):
                pending = pool.submit(writer.write, "output\n")
                assert observed.contended.wait(5), "write bypassed the paint's lock"
                assert stream.getvalue() == ""
                assert not pending.done()
                stream.write("paint\n")
            assert pending.result(timeout=5) == len("output\n")
        assert stream.getvalue() == "paint\noutput\n"

    def test_writes_from_two_threads_are_not_torn(self) -> None:
        writer, stream, _lock = make()

        def emit(text: str) -> None:
            for _ in range(20):
                writer.write(text)

        threads = [threading.Thread(target=emit, args=(text,)) for text in ("aaaa", "bbbb")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        written = stream.getvalue()
        assert len(written) == 160
        assert written.count("aaaa") == 20
        assert written.count("bbbb") == 20


def toolbar_stream(original: RecordingStream, lock: Any) -> ToolbarStream:
    """Build a toolbar stream whose writes hold back a Ctrl-C, as those of a command display do."""
    app = SimpleNamespace(sigint_handler=None)
    return ToolbarStream(original, lock, SigintHold(app))  # type: ignore[arg-type]


class TestToolbarStreamRouting:
    """The stream a command writes to has three possible destinations, in priority order."""

    def make_stream(self) -> tuple[ToolbarStream, RecordingStream]:
        """Build a toolbar stream over a recording terminal stream."""
        original = RecordingStream()
        return toolbar_stream(original, threading.RLock()), original

    def test_output_goes_to_the_terminal_when_nothing_is_installed(self) -> None:
        stream, original = self.make_stream()
        stream.write("hello")
        assert original.getvalue() == "hello"

    def test_the_serializer_takes_priority_over_the_proxy(self) -> None:
        """In reserved mode the proxy's erase-and-redraw is exactly what must not happen."""
        stream, original = self.make_stream()
        proxy = RecordingStream()
        stream.proxy = proxy  # type: ignore[assignment]
        stream.serializer = SerializedTerminalWriter(original, TerminalLock())

        stream.write("hello")
        assert original.getvalue() == "hello"
        assert proxy.getvalue() == ""

    def test_the_proxy_is_used_when_no_serializer_is_installed(self) -> None:
        stream, original = self.make_stream()
        proxy = RecordingStream()
        stream.proxy = proxy  # type: ignore[assignment]

        stream.write("hello")
        assert proxy.getvalue() == "hello"
        assert original.getvalue() == ""

    def test_the_routing_lock_is_released_before_the_terminal_is_taken(self) -> None:
        """Lock order: a routing lock held into the terminal transaction is the deadlock."""
        original = RecordingStream()
        routing = threading.RLock()
        stream = toolbar_stream(original, routing)
        stream.serializer = SerializedTerminalWriter(original, TerminalLock())

        held: list[bool] = []
        real_write = original.write

        def watched(text: str) -> int:
            # Asked from another thread: the routing lock is re-entrant, so the writing
            # thread could always take it again regardless of whether it still holds it.
            def probe() -> None:
                acquired = routing.acquire(blocking=False)
                held.append(not acquired)
                if acquired:
                    routing.release()

            prober = threading.Thread(target=probe)
            prober.start()
            prober.join(timeout=5)
            return real_write(text)

        original.write = watched  # type: ignore[method-assign]
        worker = threading.Thread(target=lambda: stream.write("hello"))
        worker.start()
        worker.join(timeout=5)
        assert held == [False]

    def test_flushing_follows_the_same_priority(self) -> None:
        stream, original = self.make_stream()
        stream.serializer = SerializedTerminalWriter(original, TerminalLock())
        stream.flush()
        assert original.flushes >= 1


class FailingStream(RecordingStream):
    """A terminal that fails a chosen operation, having possibly emitted something first."""

    def __init__(self, fail_write: bool = False, fail_flush: bool = False) -> None:
        super().__init__()
        self._fail_write = fail_write
        self._fail_flush = fail_flush

    def write(self, text: str) -> int:
        if self._fail_write:
            super().write(text[:3])
            raise OSError("terminal went away")
        return super().write(text)

    def flush(self) -> None:
        super().flush()
        if self._fail_flush:
            raise OSError("terminal went away")


class TestFailedWrites:
    def test_a_failed_write_still_invalidates(self) -> None:
        """Part of the output may be on the screen; the bridge cannot be left believing not."""
        bridge = RecordingBridge()
        writer = SerializedTerminalWriter(FailingStream(fail_write=True), TerminalLock(), bridge)
        with pytest.raises(OSError, match="terminal went away"):
            writer.write("hello")
        assert len(bridge.notes) == 1
        assert bridge.notes[0] is not None

    def test_a_failed_flush_still_invalidates(self) -> None:
        bridge = RecordingBridge()
        writer = SerializedTerminalWriter(FailingStream(fail_flush=True), TerminalLock(), bridge)
        with pytest.raises(OSError, match="terminal went away"):
            writer.write("hello")
        assert len(bridge.notes) == 1

    def test_the_original_failure_is_what_reaches_the_caller(self) -> None:
        bridge = RecordingBridge()
        writer = SerializedTerminalWriter(FailingStream(fail_write=True), TerminalLock(), bridge)
        with pytest.raises(OSError, match="terminal went away"):
            writer.write("hello")

    def test_the_invalidation_happens_inside_the_transaction(self) -> None:
        """Told after the lock is given up, it would describe a terminal already changed."""
        bridge = RecordingBridge()
        writer = SerializedTerminalWriter(FailingStream(fail_flush=True), TerminalLock(), bridge)
        with pytest.raises(OSError, match="terminal went away"):
            writer.write("hello")
        assert bridge.notes[0] is not None


class CountingLock:
    """A routing lock that counts how many times it was taken."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.acquisitions = 0

    def __enter__(self) -> Self:
        self._lock.acquire()
        self.acquisitions += 1
        return self

    def __exit__(self, *args: object) -> None:
        self._lock.release()

    def acquire(self, *args: Any, **kwargs: Any) -> bool:
        self.acquisitions += 1
        return self._lock.acquire(*args, **kwargs)

    def release(self) -> None:
        self._lock.release()


class TestRoutingIsDecidedOnce:
    """One acquisition per write, or the destination can change between the two."""

    def test_a_legacy_write_takes_the_routing_lock_once(self) -> None:
        lock = CountingLock()
        stream = toolbar_stream(RecordingStream(), lock)
        stream.write("hello")
        assert lock.acquisitions == 1

    def test_a_serialized_write_takes_the_routing_lock_once(self) -> None:
        lock = CountingLock()
        original = RecordingStream()
        stream = toolbar_stream(original, lock)
        stream.serializer = SerializedTerminalWriter(original, TerminalLock())
        stream.write("hello")
        assert lock.acquisitions == 1

    def test_a_flush_takes_the_routing_lock_once(self) -> None:
        lock = CountingLock()
        stream = toolbar_stream(RecordingStream(), lock)
        stream.flush()
        assert lock.acquisitions == 1

    def test_a_serializer_installed_after_the_decision_is_not_missed_by_the_next_write(self) -> None:
        """A write in flight keeps its destination; the one after it sees the new one."""
        original = RecordingStream()
        stream = toolbar_stream(original, threading.RLock())
        stream.write("before")
        stream.serializer = SerializedTerminalWriter(original, TerminalLock())
        stream.write("after")
        assert original.transactions[0] is None
        assert original.transactions[-1] is not None


class RecordingWriter:
    """A stand-in for a writer, which records what is written with it."""

    def __init__(self, written: list[tuple[str, str]], name: str) -> None:
        self._written = written
        self._name = name

    def write(self, data: str) -> int:
        self._written.append((self._name, data))
        return len(data)


class TestOutputHold:
    def test_nothing_is_kept_until_it_is_started(self) -> None:
        hold = OutputHold(TerminalLock())
        assert hold.keep(RecordingWriter([], "out"), "text") is False

    def test_what_is_kept_is_written_in_order_once_released(self) -> None:
        written: list[tuple[str, str]] = []
        out, err = RecordingWriter(written, "out"), RecordingWriter(written, "err")
        hold = OutputHold(TerminalLock())
        hold.start()
        for writer, data in [(out, "a"), (out, "b"), (err, "c"), (out, "d")]:
            assert hold.keep(writer, data) is True
        hold.release()
        assert written == [("out", "ab"), ("err", "c"), ("out", "d")]
        assert hold.keep(out, "e") is False

    def test_only_the_newest_output_is_kept_past_the_limit(self) -> None:
        """A thread which goes on writing while a pager is left open does not grow what is held without end."""
        written: list[tuple[str, str]] = []
        out = RecordingWriter(written, "out")
        hold = OutputHold(TerminalLock(), limit=10)
        hold.start()
        for data in ["1111\n", "2222\n", "3333\n", "4444\n"]:
            hold.keep(out, data)
        hold.release()
        assert written == [
            ("out", "[10 characters of output were dropped while the pager was open]\n"),
            ("out", "3333\n4444\n"),
        ]

    def test_the_newest_write_is_kept_however_long(self) -> None:
        written: list[tuple[str, str]] = []
        out = RecordingWriter(written, "out")
        hold = OutputHold(TerminalLock(), limit=3)
        hold.start()
        hold.keep(out, "ab")
        hold.keep(out, "a long line\n")
        hold.release()
        assert written == [
            ("out", "[2 characters of output were dropped while the pager was open]\n"),
            ("out", "a long line\n"),
        ]

    def test_what_was_dropped_is_not_told_of_again(self) -> None:
        written: list[tuple[str, str]] = []
        out = RecordingWriter(written, "out")
        hold = OutputHold(TerminalLock(), limit=3)
        hold.start()
        hold.keep(out, "abcd")
        hold.keep(out, "efgh")
        hold.release()
        written.clear()
        hold.start()
        hold.keep(out, "ij")
        hold.release()
        assert written == [("out", "ij")]
