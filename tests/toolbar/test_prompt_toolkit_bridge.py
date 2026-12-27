"""Tests for preparing, committing and recovering renderer frames.

The property underneath many of them is that a frame the terminal never received must never
become the baseline the next frame is diffed against: upstream advances its own state while it
renders, so discarding the *output* is only half of discarding the frame.

The renderer here is a real prompt-toolkit renderer driving a real application, so the
recorded operations and the flags left behind are the ones production would see.
"""

import asyncio
import threading
import time
from collections import deque
from concurrent.futures import Future
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.input import DummyInput
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.renderer import CPR_Support

from cmd2.toolbar.output_recorder import PreflightFacts
from cmd2.toolbar.prompt_toolkit_bridge import (
    PromptToolkitBridge,
    ReservedModeFailureError,
)
from cmd2.toolbar.terminal_display import TerminalDisplay
from cmd2.toolbar.terminal_transaction import TerminalLock

from .support import TtyStringIO, current_transaction


class NativeCursorOutput(Vt100_Output):
    """A backend that reports the cursor at once and never answers a report, as Windows does.

    ``Windows10_Output`` serves ``get_rows_below_cursor_position`` from the console API and
    declares ``responds_to_cpr`` false: the row is available synchronously, so a request is
    never sent and a reply never arrives.
    """

    rows_below = 0
    column = 1

    def get_rows_below_cursor_position(self) -> int:
        return self.rows_below

    def get_win32_screen_buffer_info(self) -> SimpleNamespace:
        size = self.get_size()
        return SimpleNamespace(
            dwCursorPosition=SimpleNamespace(X=self.column - 1),
            srWindow=SimpleNamespace(Left=0, Top=0),
            # prompt-toolkit's size leaves out the last column, for the console not to wrap what it draws
            dwSize=SimpleNamespace(X=size.columns + 1, Y=size.rows),
        )

    def write_raw(self, data: str) -> None:
        super().write_raw(data)
        if data == "\r\n":
            self.column = 1
            self.rows_below -= 1

    @property
    def responds_to_cpr(self) -> bool:
        return False


@pytest.fixture
def qualified_native_double(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat the native-cursor double as a qualified backend, so the harness can reserve."""
    import cmd2.toolbar.terminal_display as td

    name = f"{NativeCursorOutput.__module__}.{NativeCursorOutput.__qualname__}"
    monkeypatch.setattr(td, "_QUALIFIED_BACKENDS", td._QUALIFIED_BACKENDS | {name})


class Harness:
    """A real application over a reserved terminal, with the stream it writes to."""

    def __init__(
        self,
        rows: int = 24,
        columns: int = 40,
        reserved_rows: int = 1,
        content: Any = "hello",
        lock: TerminalLock | None = None,
        backend_type: type[Vt100_Output] = Vt100_Output,
    ) -> None:
        self.stream = TtyStringIO()
        self.size = Size(rows=rows, columns=columns)
        self.backend = backend_type(self.stream, lambda: self.size)
        self.display = TerminalDisplay(self.backend, reserved_rows=reserved_rows)
        assert self.display.acquire() is True
        self.lock = lock or TerminalLock()
        self.app: Application[Any] = Application(
            layout=Layout(Window(FormattedTextControl(content))),
            output=self.display.output,
            input=DummyInput(),
        )
        self.bridge = PromptToolkitBridge(renderer=self.app.renderer, display=self.display, lock=self.lock)
        self.bridge.set_prompt_anchor(1)
        self.clear()

    @property
    def renderer(self) -> Any:
        """The application's renderer."""
        return self.app.renderer

    def clear(self) -> str:
        """Take everything written so far, leaving the stream empty."""
        written = self.stream.getvalue()
        self.stream.truncate(0)
        self.stream.seek(0)
        return written

    def written(self) -> str:
        """What has been written since the last clear."""
        return self.stream.getvalue()

    def prepare(self) -> Any:
        """Prepare one frame, as the bridge's caller would."""
        with set_app(self.app):
            return self.bridge.prepare(self.app)

    def render(self) -> bool:
        """Prepare and commit one frame."""
        prepared = self.prepare()
        assert prepared is not None
        return self.bridge.commit(prepared)

    def resize(self, rows: int, columns: int = 40) -> None:
        """Resize the terminal and re-establish the reservation for the new geometry."""
        self.size = Size(rows=rows, columns=columns)
        self.display.reconfigure()

    def resynchronize(self) -> None:
        """Run recovery in the application's context."""
        with set_app(self.app):
            self.bridge.resynchronize()


class TestPreparation:
    def test_preparation_writes_nothing_to_the_terminal(self) -> None:
        harness = Harness()
        assert harness.prepare() is not None
        assert harness.written() == ""

    def test_render_callbacks_run_before_terminal_commit(self) -> None:
        """Layout and style callbacks are application code, and must not run while the terminal is held."""
        seen: list[object] = []

        def content() -> str:
            seen.append(current_transaction())
            return "hello"

        harness = Harness(content=content)
        assert harness.prepare() is not None
        assert seen
        assert all(state is None for state in seen)

    def test_the_prepared_frame_is_what_gets_emitted(self) -> None:
        harness = Harness()
        assert harness.render() is True
        assert "hello" in harness.written()

    def test_preparation_does_not_advance_the_backend(self) -> None:
        """A discarded frame must leave no trace in the backend's own buffering."""
        harness = Harness()
        harness.prepare()
        harness.backend.flush()
        assert harness.written() == ""

    def test_the_application_renders_against_the_usable_height(self) -> None:
        """The reservation is subtracted once: 24 physical rows, one reserved, 23 usable."""
        harness = Harness(rows=24, reserved_rows=1)
        prepared = harness.prepare()
        assert prepared is not None
        assert prepared.batch.facts.size == Size(rows=23, columns=40)

    def test_a_failing_preparation_asks_for_resynchronization(self) -> None:
        def boom() -> str:
            raise RuntimeError("layout failed")

        harness = Harness(content=boom)
        with pytest.raises(RuntimeError, match="layout failed"):
            harness.prepare()
        assert harness.bridge.needs_resynchronization is True
        assert harness.written() == ""

    def test_no_frame_is_prepared_while_resynchronization_is_owed(self) -> None:
        harness = Harness()
        harness.bridge.require_resynchronization("test")
        assert harness.prepare() is None


class TestCommitValidation:
    def test_stale_prepared_frame_never_becomes_diff_baseline(self) -> None:
        """Output written in between drops the batch without emitting it, and the screen the
        uncommitted frame advanced to never becomes the next frame's baseline."""
        harness = Harness()
        assert harness.render() is True
        committed = harness.renderer._last_screen
        assert committed is not None

        # Preparing advances the renderer's own last screen to a frame nothing has emitted.
        prepared = harness.prepare()
        assert prepared is not None
        assert harness.renderer._last_screen is not committed
        harness.clear()

        harness.bridge.note_managed_write()
        assert harness.bridge.commit(prepared) is False

        assert harness.written() == ""
        # The baseline is the last committed screen, not the advance the uncommitted frame
        # made -- which the terminal never received.
        assert harness.renderer._last_screen is committed
        assert harness.bridge.in_flight is None

    def test_a_resize_between_prepare_and_commit_retires_the_batch(self) -> None:
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.size = Size(rows=12, columns=40)
        harness.display.reconfigure()
        harness.clear()
        assert harness.bridge.commit(prepared) is False
        assert harness.written() == ""

    def test_an_owner_change_retires_the_batch(self) -> None:
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.note_owner_change()
        assert harness.bridge.commit(prepared) is False

    def test_a_content_invalidation_does_not_authorize_a_stale_batch(self) -> None:
        """Content generation is tracked separately so it cannot mask a real invalidation."""
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.note_managed_write()
        harness.bridge.note_content_change()
        assert harness.bridge.commit(prepared) is False

    def test_a_content_invalidation_alone_does_not_retire_a_batch(self) -> None:
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.note_content_change()
        assert harness.bridge.commit(prepared) is True

    def test_the_committed_frame_is_the_next_diff_baseline(self) -> None:
        harness = Harness()
        harness.render()
        assert harness.renderer._last_screen is not None
        assert harness.bridge.needs_resynchronization is False

    def test_uncommitted_frame_metadata_is_not_dispatched(self) -> None:
        """The handlers and windows of a prepared frame are provisional, and unused until it is committed."""
        harness = Harness()
        assert harness.bridge.can_dispatch_input is True
        prepared = harness.prepare()
        assert prepared is not None
        # A frame is prepared but not committed: its handlers and windows are provisional.
        assert harness.bridge.can_dispatch_input is False
        assert harness.bridge.commit(prepared) is True
        # Committed: the metadata now describes the screen the terminal received.
        assert harness.bridge.can_dispatch_input is True


class TestPartialCommitFailure:
    def test_partial_commit_failure_does_not_replay_frame(self) -> None:
        """Some of its bytes are already out, and writing it again would duplicate them."""
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.clear()

        failures = {"count": 0}
        real_write = harness.backend.write_raw

        def failing_write_raw(data: str) -> None:
            failures["count"] += 1
            if failures["count"] == 3:
                raise OSError("terminal went away")
            real_write(data)

        harness.backend.write_raw = failing_write_raw  # type: ignore[method-assign]
        assert harness.bridge.commit(prepared) is False
        harness.backend.write_raw = real_write  # type: ignore[method-assign]

        assert harness.bridge.needs_resynchronization is True
        assert harness.renderer._last_screen is None
        emitted = harness.clear()

        # The batch is not replayed: a retry would duplicate whatever already reached the
        # terminal, and nothing here knows how much that was.
        assert harness.bridge.commit(prepared) is False
        assert harness.written() == ""
        assert emitted != ""

    def test_failed_cleanup_stops_reserved_emission(self) -> None:
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None

        def always_fails(data: str) -> None:
            raise OSError("terminal went away")

        harness.backend.write_raw = always_fails  # type: ignore[method-assign]
        assert harness.bridge.commit(prepared) is False
        assert harness.bridge.reserved_emission_stopped is True

    @staticmethod
    def full_screen(content: Any = "hello") -> Harness:
        """Build a harness whose application draws on the alternate screen."""
        harness = Harness(content=content)
        harness.app.full_screen = harness.renderer.full_screen = True
        return harness

    @staticmethod
    def fail_once(target: Any, name: str) -> None:
        """Make one call of a method raise, as a terminal which went away for a moment would."""
        real = getattr(target, name)

        def failing(*_args: Any) -> None:
            setattr(target, name, real)
            raise OSError("terminal went away")

        setattr(target, name, failing)

    def test_a_frame_whose_retained_toolbar_cannot_be_cleared_has_not_switched_screens(self) -> None:
        """Clearing the bar a pager kept comes before the frame, so none of the frame was sent.

        The renderer noted the frame's switch to the alternate screen while preparing it. Left
        believing in it, it prepares the next frame without one, and that is drawn over the
        main screen.
        """
        harness = self.full_screen()
        prepared = harness.prepare()
        assert prepared is not None
        assert harness.renderer._in_alternate_screen is True
        harness.clear()

        self.fail_once(harness.display, "clear_deferred_band")
        assert harness.bridge.commit(prepared) is False
        assert harness.bridge.needs_resynchronization is True
        assert harness.renderer._in_alternate_screen is False
        # No switch was sent, so none is undone
        assert "\x1b[?1049" not in harness.clear()

        harness.resynchronize()
        harness.clear()
        assert harness.render() is True
        emitted = harness.written()
        assert emitted.count("\x1b[?1049h") == 1
        assert emitted.index("\x1b[?1049h") < emitted.index("hello")

    @pytest.mark.parametrize("fails", ["enter_alternate_screen", "write"])
    def test_a_frame_partly_emitted_with_its_switch_ends_on_the_main_screen(self, fails) -> None:
        """Whether the switch reached the terminal is not known, so the main screen is made known.

        The failure is in the switch itself or in what the frame draws after it. Either way
        the terminal is sent back to the main screen and the renderer told it is there, so
        the next frame switches again instead of being drawn wherever the terminal was left.
        """
        harness = self.full_screen()
        prepared = harness.prepare()
        assert prepared is not None
        harness.clear()

        self.fail_once(harness.backend, fails)
        assert harness.bridge.commit(prepared) is False
        emitted = harness.clear()
        assert emitted.count("\x1b[?1049l") == 1
        if fails == "enter_alternate_screen":
            assert "\x1b[?1049h" not in emitted
        else:
            assert emitted.index("\x1b[?1049h") < emitted.index("\x1b[?1049l")
        assert "hello" not in emitted
        assert harness.renderer._in_alternate_screen is False
        assert harness.bridge.reserved_emission_stopped is False
        # The reservation given up for the alternate screen is back with the main one
        assert harness.display.is_reserved is True

        harness.resynchronize()
        harness.clear()
        assert harness.render() is True
        emitted = harness.written()
        assert emitted.count("\x1b[?1049h") == 1
        assert emitted.index("\x1b[?1049h") < emitted.index("hello")
        assert harness.renderer._in_alternate_screen is True

    def test_a_later_frame_partly_emitted_on_the_alternate_screen_is_followed_by_a_whole_one(self) -> None:
        """A frame drawn after the switch fails part-way: the next one switches again and starts over.

        Recovery finds the cursor's row and tells the renderer its screen is unknown. Staying
        on the alternate screen, the next frame would be drawn from that row down.
        """
        text = ["hello"]
        harness = self.full_screen(content=lambda: text[0])
        assert harness.render() is True
        assert harness.renderer._in_alternate_screen is True
        text[0] = "another page"
        # What a control shows is kept for as long as this stays the same
        harness.app.render_counter += 1
        prepared = harness.prepare()
        assert prepared is not None
        harness.clear()

        self.fail_once(harness.backend, "write")
        assert harness.bridge.commit(prepared) is False
        emitted = harness.clear()
        assert "\x1b[?1049h" not in emitted
        assert emitted.count("\x1b[?1049l") == 1
        assert harness.renderer._in_alternate_screen is False

        harness.resynchronize()
        harness.clear()
        assert harness.render() is True
        emitted = harness.written()
        assert emitted.index("\x1b[?1049h") < emitted.index("another page")

    def test_a_terminal_which_cannot_be_sent_back_to_the_main_screen_stops_reserved_emission(self) -> None:
        """The renderer is still told it is on the main screen, for whoever renders next."""
        harness = self.full_screen()
        prepared = harness.prepare()
        assert prepared is not None

        def always_fails(*_args: Any) -> None:
            raise OSError("terminal went away")

        harness.backend.write = always_fails  # type: ignore[method-assign]
        harness.backend.quit_alternate_screen = always_fails  # type: ignore[method-assign]
        assert harness.bridge.commit(prepared) is False
        assert harness.bridge.reserved_emission_stopped is True
        assert harness.renderer._in_alternate_screen is False

    def test_nothing_is_prepared_once_reserved_emission_has_stopped(self) -> None:
        harness = Harness()
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        assert harness.prepare() is None


class TestRecovery:
    def test_discarded_frame_resynchronizes_terminal_modes(self) -> None:
        """The renderer remembers a mode as set, and never sends its sequence again on its own."""
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        # Preparation advanced the flag even though the terminal saw nothing.
        assert harness.renderer._bracketed_paste_enabled is True
        harness.bridge.note_managed_write(prompt_anchor=1)
        harness.bridge.commit(prepared)
        harness.clear()

        harness.resynchronize()
        written = harness.written()
        assert "\x1b[?2004h" in written  # bracketed paste, re-established physically
        assert harness.renderer._bracketed_paste_enabled is True
        assert harness.renderer._last_screen is None
        assert harness.renderer._last_size is None
        assert harness.renderer._last_style is None
        assert harness.renderer._last_cursor_shape is None

    def test_recovery_restores_the_baseline_only_after_a_full_frame(self) -> None:
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.note_managed_write(prompt_anchor=1)
        harness.bridge.commit(prepared)
        harness.resynchronize()
        harness.clear()
        assert harness.render() is True
        assert "hello" in harness.written()

    def test_discarded_frame_recovers_current_prompt_origin(self) -> None:
        """Output written in between scrolled the prompt, so where the renderer left the cursor is wrong."""
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.note_managed_write()
        harness.bridge.set_prompt_anchor(9)
        harness.bridge.commit(prepared)
        harness.clear()

        harness.resynchronize()
        assert "\x1b[9;1H" in harness.written()
        assert harness.renderer._cursor_pos == Point(x=0, y=0)

    @staticmethod
    def reported(row: int) -> Harness:
        """Build a harness whose terminal has just said which row the cursor is on."""
        harness = Harness(reserved_rows=2)
        harness.bridge.request_cursor_position()
        assert harness.bridge.report_cursor_row(row) is True
        harness.bridge.require_resynchronization("test")
        harness.clear()
        return harness

    def test_a_cursor_which_is_on_the_reported_row_is_not_sent_to_it(self) -> None:
        """A window which is dragged may have moved it to another row, with the text it is in."""
        harness = self.reported(9)
        harness.resynchronize()
        assert harness.written().startswith("\r\x1b[?2004h")
        assert harness.renderer._cursor_pos == Point(x=0, y=0)
        assert harness.renderer._min_available_height == 22 - 9 + 1

    def test_a_cursor_which_a_frame_has_moved_is_sent_to_the_reported_row(self) -> None:
        """It is where the frame left it, which can be a row further down."""
        harness = self.reported(9)
        harness.resynchronize()
        assert harness.render() is True
        harness.bridge.require_resynchronization("test")
        harness.clear()
        harness.resynchronize()
        assert "\x1b[9;1H" in harness.written()

    def test_a_cursor_which_is_on_another_row_than_the_prompt_starts_on_is_sent_to_it(self) -> None:
        harness = self.reported(9)
        harness.bridge.set_prompt_anchor(8)
        harness.resynchronize()
        assert "\x1b[8;1H" in harness.written()

    def test_a_cursor_which_output_has_moved_is_sent_to_the_row_given_for_it(self) -> None:
        harness = self.reported(9)
        harness.bridge.note_managed_write(prompt_anchor=9)
        harness.resynchronize()
        assert "\x1b[9;1H" in harness.written()

    def test_recovery_without_a_known_origin_fails_explicitly(self) -> None:
        """Guessing an origin would paint the prompt over committed output."""
        harness = Harness()
        harness.bridge.forget_prompt_anchor()
        harness.backend.enable_cpr = False
        with pytest.raises(ReservedModeFailureError), set_app(harness.app):
            harness.bridge.resynchronize()

    def test_recovery_invalidates_provisional_mouse_metadata(self) -> None:
        harness = Harness()
        harness.render()
        handlers = harness.renderer.mouse_handlers
        harness.resynchronize()
        assert harness.renderer.mouse_handlers is not handlers

    def test_recovery_reestablishes_available_height_from_the_origin(self) -> None:
        """A visible marker does not prove prompt geometry; height has to be re-established.

        Zeroing it would leave ``height_is_known`` false while input was allowed to resume,
        which is the same invalid state recovery exists to leave behind.
        """
        harness = Harness(rows=24, reserved_rows=1)
        harness.bridge.set_prompt_anchor(6)
        harness.renderer._min_available_height = 17
        harness.resynchronize()
        assert harness.renderer._min_available_height == 23 - 6 + 1
        assert harness.renderer.height_is_known is True

    def test_recovery_does_not_use_the_upstream_reset(self) -> None:
        """Upstream reset() emits operations and rewrites available-height bookkeeping."""
        harness = Harness()
        calls: list[int] = []
        harness.renderer.reset = lambda *args, **kwargs: calls.append(1)  # type: ignore[method-assign]
        harness.resynchronize()
        assert calls == []

    def test_the_narrow_reset_names_fields_this_prompt_toolkit_has(self) -> None:
        """A field which prompt-toolkit renames must fail here, not silently do nothing."""
        harness = Harness()
        for name in (
            "_last_screen",
            "_last_size",
            "_last_style",
            "_last_cursor_shape",
            "_cursor_pos",
            "_min_available_height",
            "_bracketed_paste_enabled",
            "_mouse_support_enabled",
            "_cursor_key_mode_reset",
            "mouse_handlers",
        ):
            assert hasattr(harness.renderer, name), name


class TestInvalidationCoalescing:
    def test_repeated_invalidation_yields_to_managed_output(self) -> None:
        """Many writes in a row lead to one redraw, not to one each."""
        harness = Harness()
        scheduled: list[int] = []
        harness.bridge.set_redraw_scheduler(lambda: scheduled.append(1))

        for _ in range(5):
            harness.bridge.note_managed_write(prompt_anchor=1)

        assert len(scheduled) == 1
        assert harness.bridge.redraw_pending is True

        harness.resynchronize()
        assert harness.render() is True
        assert harness.bridge.redraw_pending is False

    def test_a_redraw_is_requested_again_after_it_is_served(self) -> None:
        harness = Harness()
        scheduled: list[int] = []
        harness.bridge.set_redraw_scheduler(lambda: scheduled.append(1))
        harness.bridge.note_managed_write(prompt_anchor=1)
        harness.resynchronize()
        harness.render()
        harness.bridge.note_managed_write(prompt_anchor=1)
        assert len(scheduled) == 2


class TestCursorPositionReports:
    @pytest.mark.parametrize("reserved", [1, 2, 3])
    def test_cpr_uses_row_one_coordinate_contract(self, reserved: int) -> None:
        """A valid row yields exactly U - r + 1 because the region is anchored at row one."""
        usable = 24 - reserved
        for row in (4, usable):
            harness = Harness(rows=24, reserved_rows=reserved)
            assert harness.bridge.request_cursor_position() is True
            assert harness.bridge.report_cursor_row(row) is True
            assert harness.renderer._min_available_height == usable - row + 1

    @pytest.mark.parametrize(
        ("reserved", "row", "upstream_height"), [(1, 24, 0), (2, 23, 0), (2, 24, -1), (3, 22, 0), (3, 23, -1), (3, 24, -2)]
    )
    def test_cpr_in_reserved_band_is_rejected(self, reserved: int, row: int, upstream_height: int) -> None:
        """prompt-toolkit counts the rows from the cursor down: none on the band's first row, fewer than none below."""
        harness = Harness(rows=24, reserved_rows=reserved)
        harness.bridge.request_cursor_position()
        assert (24 - reserved) - row + 1 == upstream_height
        assert harness.bridge.report_cursor_row(row) is False
        assert harness.renderer._min_available_height == 0
        assert harness.bridge.needs_resynchronization is True

    def test_the_prompt_starts_as_many_rows_above_the_cursor_as_the_renderer_put_it(self) -> None:
        harness = Harness(content="one\ntwo\nthree")
        harness.renderer._cursor_pos = Point(x=3, y=2)
        harness.bridge.request_cursor_position()
        assert harness.bridge.report_cursor_row(9) is True
        assert harness.bridge.prompt_anchor == 7
        assert harness.renderer._min_available_height == 23 - 7 + 1
        harness.bridge.require_resynchronization("test")
        harness.clear()
        harness.resynchronize()
        # Moved from where it is, since the rows can have other numbers by the time this is read
        assert harness.written().startswith("\r\x1b[2A\x1b[?2004h")
        assert harness.renderer._cursor_pos == Point(x=0, y=0)
        # It is there now, and is not moved up again
        harness.bridge.require_resynchronization("test")
        harness.clear()
        harness.resynchronize()
        assert harness.written().startswith("\r\x1b[?2004h")

    def test_a_prompt_which_has_scrolled_off_the_top_starts_on_the_first_row(self) -> None:
        harness = Harness()
        harness.renderer._cursor_pos = Point(x=3, y=5)
        harness.bridge.request_cursor_position()
        assert harness.bridge.report_cursor_row(3) is True
        assert harness.bridge.prompt_anchor == 1
        harness.bridge.require_resynchronization("test")
        harness.clear()
        harness.resynchronize()
        # Which goes no further than the first row
        assert harness.written().startswith("\r\x1b[5A\x1b[?2004h")

    def test_a_frame_drawn_before_the_reply_does_not_move_the_prompt(self) -> None:
        """The terminal says where the cursor was when it was asked, which was before the frame."""
        harness = Harness(content="one\ntwo\nthree")
        harness.bridge.request_cursor_position()
        harness.renderer._cursor_pos = Point(x=3, y=2)
        assert harness.bridge.report_cursor_row(9) is True
        assert harness.bridge.prompt_anchor == 9

    @pytest.mark.parametrize("asks", [True, False], ids=["asked for", "read from the console"])
    def test_the_cursor_is_not_in_the_prompt_once_another_program_had_the_terminal(
        self, asks, qualified_native_double
    ) -> None:
        harness = Harness(content="one\ntwo\nthree", backend_type=Vt100_Output if asks else NativeCursorOutput)
        harness.renderer._cursor_pos = Point(x=3, y=2)
        harness.backend.rows_below = 24 - 9 + 1
        harness.bridge.note_handoff("test")
        harness.resynchronize()
        if asks:
            assert harness.bridge.report_cursor_row(9) is True
        assert harness.bridge.prompt_anchor == 9

    def test_a_rejected_reply_settles_the_pending_request(self) -> None:
        """A stuck future would leave the renderer waiting for a report that never comes."""
        harness = Harness()
        harness.bridge.request_cursor_position()
        harness.bridge.report_cursor_row(24)
        assert harness.renderer.waiting_for_cpr is False

    @pytest.mark.parametrize("reason", ["not asked for", "out of date", "in the band"])
    def test_a_rejected_reply_still_says_that_the_terminal_reports_its_cursor(self, reason) -> None:
        """The renderer takes a terminal which has not answered in two seconds for one which cannot."""
        harness = Harness()
        if reason != "not asked for":
            harness.bridge.request_cursor_position()
        if reason == "out of date":
            harness.bridge.note_managed_write(data="output\n")
        assert harness.bridge.report_cursor_row(24 if reason == "in the band" else 4) is False
        assert harness.renderer.cpr_support is CPR_Support.SUPPORTED

    def erased(self, **kwargs) -> Harness:
        """A prompt which has been erased, as for output above it, and the cursor asked for since."""
        harness = Harness(**kwargs)
        harness.bridge.bind(harness.app)
        assert harness.render()
        with set_app(harness.app):
            harness.renderer.erase()
        harness.clear()
        harness.bridge.request_cursor_position()
        return harness

    @pytest.mark.parametrize(("row", "origin"), [(9, 10), (22, 23), (23, 23)])
    def test_a_line_which_something_left_unfinished_is_ended_before_the_prompt(self, row, origin) -> None:
        """The first frame deletes the row which the cursor is on. On the last one, a new line scrolls."""
        harness = self.erased()
        harness.bridge.request_cursor_position()
        harness.clear()
        assert harness.bridge.report_cursor_row(row, 7) is True
        assert harness.written() == "\r\n"
        assert harness.bridge.prompt_anchor == origin
        assert harness.renderer._min_available_height == 23 - origin + 1
        # The cursor was asked for twice, and the other answer is from before the line was ended
        assert harness.bridge.report_cursor_row(row, 7) is False
        assert harness.written() == "\r\n"
        assert harness.bridge.prompt_anchor == origin
        harness.clear()
        harness.resynchronize()
        assert harness.written().startswith("\r\x1b[?2004h")

    def test_a_line_which_is_finished_is_not_ended_again(self) -> None:
        harness = self.erased()
        harness.clear()
        assert harness.bridge.report_cursor_row(9, 1) is True
        assert harness.written() == ""
        assert harness.bridge.prompt_anchor == 9

    def test_a_cursor_in_the_prompt_is_not_in_an_unfinished_line(self) -> None:
        harness = self.erased()
        assert harness.bridge.report_cursor_row(9, 1) is True
        harness.resynchronize()
        assert harness.render()
        harness.bridge.request_cursor_position()
        harness.clear()
        assert harness.bridge.report_cursor_row(9, 7) is True
        assert harness.written() == ""

    def test_a_line_in_progress_is_not_ended_while_a_command_has_the_terminal(self) -> None:
        harness = self.erased()
        harness.bridge.set_render_suppressed(True)
        harness.clear()
        assert harness.bridge.report_cursor_row(9, 7) is True
        assert harness.written() == ""

    def test_an_uncorrelated_late_reply_is_dropped(self) -> None:
        harness = Harness()
        assert harness.bridge.report_cursor_row(4) is False
        assert harness.renderer._min_available_height == 0

    def test_a_stale_generation_reply_cannot_satisfy_a_newer_request(self) -> None:
        """A reply does not say which request it answers. They are matched by their order."""
        harness = Harness()
        harness.bridge.request_cursor_position()
        harness.size = Size(rows=12, columns=40)
        harness.display.reconfigure()
        harness.bridge.note_geometry_change()
        harness.bridge.request_cursor_position()

        # The first reply belongs to the request made before the resize.
        assert harness.bridge.report_cursor_row(4) is False
        assert harness.renderer._min_available_height == 0
        # The second one is the current generation's and is accepted.
        assert harness.bridge.report_cursor_row(4) is True
        assert harness.renderer._min_available_height == 11 - 4 + 1

    def test_cpr_request_cannot_interleave_with_paint(self) -> None:
        """The request is emitted in its own transaction, never inside another one."""
        harness = Harness()
        seen: list[object] = []
        real_ask = harness.backend.ask_for_cpr

        def watched_ask() -> None:
            seen.append(current_transaction())
            real_ask()

        harness.backend.ask_for_cpr = watched_ask  # type: ignore[method-assign]
        harness.bridge.request_cursor_position()
        assert len(seen) == 1
        state = seen[0]
        assert state is not None
        assert state.kind == "cursor position request"

    def test_no_request_is_made_when_the_backend_does_not_answer(self) -> None:
        harness = Harness()
        harness.backend.enable_cpr = False
        assert harness.bridge.request_cursor_position() is False


@pytest.mark.usefixtures("qualified_native_double")
class TestNativeCursorRecovery:
    """Windows never answers a cursor report; the console API says where the cursor is instead.

    The named regression: with the origin forgotten after managed output, recovery on Windows
    used to conclude that the terminal cannot report its cursor and raise, which ended the
    application at its first prompt.
    """

    def test_an_unknown_origin_is_read_from_the_backend_without_a_report(self) -> None:
        harness = Harness(rows=24, backend_type=NativeCursorOutput)
        harness.backend.rows_below = 15  # the cursor is on physical row 10
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("a command wrote")
        harness.clear()
        harness.resynchronize()
        written = harness.written()
        assert "\x1b[10;1H" in written
        assert "\x1b[6n" not in written
        assert harness.bridge.needs_resynchronization is False
        assert harness.bridge.prompt_anchor == 10
        assert harness.renderer._min_available_height == 23 - 10 + 1

    def test_the_row_is_physical_not_reservation_adjusted(self) -> None:
        """The adapter's rows-below answer stops at the usable bottom; the origin must not."""
        harness = Harness(rows=24, backend_type=NativeCursorOutput)
        harness.backend.rows_below = 2  # physical row 23: the last usable row
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("a command wrote")
        harness.clear()
        harness.resynchronize()
        assert "\x1b[23;1H" in harness.written()
        assert harness.renderer._min_available_height == 1

    def test_a_cursor_inside_the_reserved_band_is_refused(self) -> None:
        """A row in the band would give the prompt a height of zero, and cannot be asked again."""
        harness = Harness(rows=24, backend_type=NativeCursorOutput)
        harness.backend.rows_below = 1  # the last physical row, which is the band
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("a command wrote")
        harness.clear()
        with pytest.raises(ReservedModeFailureError, match="row 24"), set_app(harness.app):
            harness.bridge.resynchronize()
        assert harness.written() == ""
        assert harness.bridge.needs_resynchronization is True

    def test_a_remembered_origin_is_used_before_the_backend_is_asked(self) -> None:
        harness = Harness(rows=24, backend_type=NativeCursorOutput)
        harness.backend.rows_below = 15
        harness.bridge.set_prompt_anchor(3)
        harness.bridge.require_resynchronization("test")
        harness.clear()
        harness.resynchronize()
        assert "\x1b[3;1H" in harness.written()

    @pytest.mark.parametrize("column", [1, 7])
    def test_a_line_which_something_left_unfinished_is_ended_before_the_prompt(self, column) -> None:
        harness = Harness(rows=24, backend_type=NativeCursorOutput)
        harness.backend.rows_below = 15
        harness.backend.column = column
        harness.bridge.bind(harness.app)
        assert harness.render()
        with set_app(harness.app):
            harness.renderer.erase()
        harness.clear()
        harness.resynchronize()
        # The row is read after the line has been ended
        assert harness.written().startswith("\r\n\x1b[11;1H" if column > 1 else "\x1b[10;1H")
        assert harness.bridge.prompt_anchor == (11 if column > 1 else 10)

    def test_a_cursor_in_the_prompt_is_not_in_an_unfinished_line(self) -> None:
        harness = Harness(rows=24, backend_type=NativeCursorOutput)
        harness.backend.rows_below = 15
        assert harness.render()
        harness.backend.column = 7
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("test")
        harness.clear()
        harness.resynchronize()
        assert harness.written().startswith("\x1b[10;1H")

    @pytest.mark.parametrize("column", [1, 7])
    def test_a_prompt_after_output_which_was_not_seen_does_not_wait(self, column) -> None:
        harness = Harness(rows=24, backend_type=NativeCursorOutput)
        harness.backend.column = column
        harness.bridge.begin_prompt()
        assert harness.written() == ("\r\n" if column > 1 else "")
        assert harness.bridge.needs_resynchronization is False


class TestPromptAfterOutputWhichWasNotSeen:
    """Without a command display nothing here knows how a command's output ended."""

    def test_the_terminal_is_asked_before_the_first_frame(self) -> None:
        harness = Harness()
        # The prompt before the command
        assert harness.render()
        harness.bridge.request_cursor_position()
        harness.clear()
        harness.bridge.begin_prompt()
        assert harness.prepare() is None
        harness.resynchronize()
        assert harness.written() == "\x1b[6n"
        # The first answer is from before the command
        assert harness.bridge.report_cursor_row(3, 1) is False
        assert harness.bridge.report_cursor_row(9, 7) is True
        assert harness.bridge.prompt_anchor == 10

    def test_the_first_frame_does_not_wait_when_a_display_saw_the_output(self) -> None:
        harness = Harness()
        harness.bridge.note_output_was_seen(True)
        harness.bridge.begin_prompt()
        assert harness.bridge.needs_resynchronization is False
        # Which goes for one prompt
        harness.bridge.begin_prompt()
        assert harness.bridge.needs_resynchronization is True
        assert harness.bridge.line_is_unknown is True
        harness.bridge.note_output_was_seen(True)
        harness.bridge.begin_prompt()
        assert harness.bridge.line_is_unknown is False

    @pytest.mark.parametrize("known", ["by the output", "by the renderer"])
    def test_the_first_frame_does_not_wait_for_a_terminal_which_does_not_answer(self, known) -> None:
        harness = Harness()
        if known == "by the output":
            harness.backend.enable_cpr = False
        else:
            harness.renderer.cpr_support = CPR_Support.NOT_SUPPORTED
        harness.bridge.begin_prompt()
        assert harness.bridge.needs_resynchronization is False


class TestRecoveryEdges:
    def test_recovery_after_reserved_emission_stopped_is_refused(self) -> None:
        harness = Harness()
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        with pytest.raises(ReservedModeFailureError), set_app(harness.app):
            harness.bridge.resynchronize()

    def test_an_unknown_origin_asks_the_terminal_and_stays_owed(self) -> None:
        """The reply establishes the origin; recovery is not finished until it arrives."""
        harness = Harness()
        harness.bridge.require_resynchronization("test")
        harness.bridge.forget_prompt_anchor()
        harness.clear()
        harness.resynchronize()
        assert "\x1b[6n" in harness.written()
        assert harness.bridge.needs_resynchronization is True

    def test_a_cursor_report_establishes_the_prompt_origin(self) -> None:
        harness = Harness()
        harness.bridge.forget_prompt_anchor()
        harness.bridge.request_cursor_position()
        assert harness.bridge.report_cursor_row(6) is True
        assert harness.bridge.prompt_anchor == 6

    def test_mouse_support_is_established_when_the_application_wants_it(self) -> None:
        harness = Harness()
        harness.renderer.mouse_support = lambda: True
        harness.clear()
        harness.resynchronize()
        assert "\x1b[?1000h" in harness.written()
        assert harness.renderer._mouse_support_enabled is True

    def test_a_rejected_reply_resolves_a_renderer_future(self) -> None:
        """Whoever asked is waiting; a rejected reply still has to settle that bookkeeping."""
        harness = Harness()
        pending: Future[None] = Future()
        harness.renderer._waiting_for_cpr_futures.append(pending)
        harness.bridge.request_cursor_position()
        assert harness.bridge.report_cursor_row(24) is False
        assert pending.done() is True


class TestBookkeeping:
    def test_content_invalidations_are_counted(self) -> None:
        harness = Harness()
        assert harness.bridge.content_generation == 0
        harness.bridge.note_content_change()
        assert harness.bridge.content_generation == 1

    def test_the_prompt_anchor_is_reported(self) -> None:
        harness = Harness()
        assert harness.bridge.prompt_anchor == 1
        harness.bridge.forget_prompt_anchor()
        assert harness.bridge.prompt_anchor is None

    def test_only_one_frame_is_in_flight_at_a_time(self) -> None:
        """Two provisional frames would mean two claims on the renderer's state."""
        harness = Harness()
        assert harness.prepare() is not None
        assert harness.prepare() is None


class TestStaleState:
    def test_a_batch_prepared_against_a_stale_size_is_not_committed(self, monkeypatch: Any) -> None:
        """The size a frame was prepared for and its generation must describe the same terminal."""
        harness = Harness(rows=24)
        capture = PreflightFacts.capture

        def capture_then_resize(output: Any) -> PreflightFacts:
            facts = capture(output)
            harness.resize(12)
            return facts

        monkeypatch.setattr(PreflightFacts, "capture", staticmethod(capture_then_resize))
        prepared = harness.prepare()
        monkeypatch.undo()
        assert prepared is not None
        assert prepared.batch.facts.size == Size(rows=23, columns=40)
        harness.clear()
        assert harness.bridge.commit(prepared) is False
        assert harness.written() == ""

    def test_a_frame_is_not_committed_while_recovery_is_owed(self) -> None:
        """A preparation which has been invalidated must not become committable.

        Owing a recovery retires the frame in flight, and that retirement is the single
        mechanism commit checks -- so this asserts it happened, not only that the commit was
        refused, since a refusal for some other reason would prove nothing.
        """
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.require_resynchronization("something invalidated the terminal")
        assert harness.bridge.in_flight is None
        harness.clear()
        assert harness.bridge.commit(prepared) is False
        assert harness.written() == ""

    def test_abandoning_reserved_emission_retires_the_frame_in_flight(self) -> None:
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        assert harness.bridge.in_flight is None
        assert harness.bridge.commit(prepared) is False

    def test_input_cannot_be_dispatched_while_a_frame_is_being_prepared(self) -> None:
        """The renderer's state is provisional from the first callback on."""
        seen: list[bool] = []
        harness = Harness(content=lambda: seen.append(harness.bridge.can_dispatch_input) or "hello")
        harness.prepare()
        assert seen
        assert not any(seen)

    def test_a_recursive_preparation_is_refused(self) -> None:
        """Two provisional frames would both claim the renderer's state."""
        recursive: list[Any] = []

        def content() -> str:
            with set_app(harness.app):
                recursive.append(harness.bridge.prepare(harness.app))
            return "hello"

        harness = Harness(content=content)
        assert harness.prepare() is not None
        assert recursive == [None]

    def test_managed_output_drops_the_frame_but_keeps_the_baseline(self) -> None:
        """Command output moves the cursor, so a frame prepared against it must not commit --
        but the committed baseline is kept, so the next frame is a no-op, not an erase over
        the output just written."""
        harness = Harness()
        assert harness.render() is True
        committed = harness.renderer._last_screen
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.note_managed_write()
        assert harness.bridge.in_flight is None
        assert harness.bridge.commit(prepared) is False
        assert harness.renderer._last_screen is committed
        assert harness.bridge.needs_resynchronization is False

    def test_output_ending_in_a_control_sequence_after_its_newline_is_finished(self) -> None:
        """A reset emitted after the newline does not make the line unfinished."""
        harness = Harness()
        harness.bridge.note_managed_write(data="line\n\x1b[0m")
        assert harness.bridge.has_unfinished_command_output is False
        harness.bridge.note_managed_write(data="line\n\x1b]0;title\x07")
        assert harness.bridge.has_unfinished_command_output is False

    def test_a_write_of_only_control_leaves_the_verdict_unchanged(self) -> None:
        """Nothing visible was written, so nothing about the line in progress changed."""
        harness = Harness()
        harness.bridge.note_managed_write(data="PARTIAL")
        assert harness.bridge.has_unfinished_command_output is True
        harness.bridge.note_managed_write(data="\x1b[0m")
        assert harness.bridge.has_unfinished_command_output is True
        harness.bridge.note_managed_write(data="\n")
        assert harness.bridge.has_unfinished_command_output is False

    @pytest.mark.parametrize("pieces", [("A\x1b", "7"), ("A\x1b", "[s"), ("A\x1b[", "s"), ("\x1b", "", "7")])
    def test_a_cursor_save_split_between_writes_is_seen(self, pieces) -> None:
        """A program which writes a byte at a time saves the cursor all the same."""
        harness = Harness()
        for piece in pieces:
            harness.bridge.note_managed_write(data=piece)
        assert harness.bridge.toolbar_has_to_wait is True

    @pytest.mark.parametrize("pieces", [("A\x1b", "[31m7"), ("A\x1b[", "1s"), ("A\x1b", "x7")])
    def test_what_only_begins_like_a_cursor_save_is_not_one(self, pieces) -> None:
        harness = Harness()
        for piece in pieces:
            harness.bridge.note_managed_write(data=piece)
        assert harness.bridge.toolbar_has_to_wait is False

    @pytest.mark.parametrize("introducer", ["\x1b]2;", "\x1bP", "\x1b_"], ids=["OSC", "DCS", "APC"])
    @pytest.mark.parametrize("end", [["\x07"], ["\x1b\\"], ["\x1b", "\\"]], ids=["BEL", "ST", "ST in two"])
    def test_the_toolbar_waits_for_the_end_of_a_string_which_a_command_sends(self, introducer, end) -> None:
        """A window title, a link or a picture can come in pieces, and anything else in between ends it."""
        harness = Harness()
        for piece in [f"A{introducer}a ti", "tle", *end[:-1]]:
            harness.bridge.note_managed_write(data=piece)
            assert harness.bridge.toolbar_has_to_wait is True
        harness.bridge.note_managed_write(data=end[-1])
        assert harness.bridge.toolbar_has_to_wait is False

    def test_a_long_string_in_many_pieces_is_examined_quickly(self) -> None:
        """A picture can be megabytes, so what has come of it is not looked at again with each piece."""
        harness = Harness()
        started = time.thread_time()
        harness.bridge.note_managed_write(data="\x1bP")
        for _ in range(300):
            harness.bridge.note_managed_write(data="x" * 4000)
        assert time.thread_time() - started < 0.25
        assert harness.bridge.toolbar_has_to_wait is True

    @pytest.mark.parametrize(
        "pieces", [("\x1b[", "0m"), ("\x1b", "[0m"), ("\x1b]2;a ti", "tle\x07"), ("\x1b]2;title\x1b", "\\")]
    )
    def test_a_sequence_in_pieces_after_the_newline_leaves_the_line_finished(self, pieces) -> None:
        """Nothing of it is visible, so the next prompt does not need a line of its own."""
        harness = Harness()
        harness.bridge.note_managed_write(data="line\n" + pieces[0])
        harness.bridge.note_managed_write(data=pieces[1])
        assert harness.bridge.has_unfinished_command_output is False

    @pytest.mark.parametrize("pieces", [("done\n", "\x1b(B\x1b[m"), ("done\n\x1b(B\x1b[m",), ("done\n\x1b(", "B")])
    def test_a_reset_which_chooses_a_character_set_is_not_text(self, pieces) -> None:
        """As "tput sgr0" writes it for most terminals."""
        harness = Harness()
        for data in pieces:
            harness.bridge.note_managed_write(data=data)
        assert harness.bridge.has_unfinished_command_output is False
        assert harness.bridge.toolbar_has_to_wait is False

    @pytest.mark.parametrize(
        ("line", "mark", "written"),
        [
            (["x" * 39 + "e"], "\u0301", "\x1b[40Ge"),
            (["x" * 39 + "e", "\u0323"], "\u0302", "\x1b[40Ge\u0323"),
            (["\u5e83" * 20], "\u3099", "\x1b[39G\u5e83"),
            # Nothing says any more what it looked like
            (["x" * 39 + "e\x1b[0m"], "\u0301", ""),
            # It is not in the last column
            (["x" * 38 + "e"], "\u0301", ""),
            # The next character does need another row
            (["x" * 39 + "e"], "n\u0303", "\r\n"),
            # A color alone does not say yet
            (["x" * 39 + "e"], "\x1b[31m", ""),
            # This is the rest of a color
            (["x" * 39 + "e", "\x1b["], "31mred", ""),
        ],
    )
    def test_an_accent_goes_on_the_character_in_the_last_column(self, line, mark, written) -> None:
        """A terminal which has forgotten that the row is full puts it on the one before that, or drops it."""
        harness = Harness(columns=40)
        for data in line:
            harness.bridge.note_managed_write(data=data)
        harness.display.terminal.cursor_was_moved = True
        harness.clear()
        harness.bridge.before_managed_write(mark)
        assert harness.written() == written

    @pytest.mark.usefixtures("qualified_native_double")
    @pytest.mark.parametrize(
        ("line", "following", "written"),
        [
            pytest.param("x" * 40, "y", "\r\n", id="full"),
            pytest.param("x" * 39, "y", "", id="one column is free"),
            pytest.param("x" * 39 + "e", "\u0301", "\x1b[40Ge", id="an accent"),
        ],
    )
    def test_a_row_is_as_long_as_the_windows_console_makes_it(self, line, following, written) -> None:
        """That is one column more than the size which prompt-toolkit gives for such a console."""
        harness = Harness(columns=39, backend_type=NativeCursorOutput)
        harness.bridge.note_managed_write(data=line)
        harness.display.terminal.cursor_was_moved = True
        harness.clear()
        harness.bridge.before_managed_write(following)
        assert harness.written() == written

    @pytest.mark.usefixtures("qualified_native_double")
    def test_a_line_whose_start_is_told_later_fills_a_row_of_the_windows_console(self) -> None:
        harness = Harness(columns=39, backend_type=NativeCursorOutput)
        harness.bridge.await_cursor_column()
        harness.bridge.note_managed_write(data="x" * 35)
        harness.bridge.note_cursor_column(6)
        harness.display.terminal.cursor_was_moved = True
        harness.clear()
        harness.bridge.before_managed_write("y")
        assert harness.written() == "\r\n"

    @pytest.mark.usefixtures("qualified_native_double")
    def test_the_toolbar_waits_where_a_row_of_a_windows_console_may_be_full(self) -> None:
        harness = Harness(columns=39, backend_type=NativeCursorOutput)
        for data, waits in [("\u2764\ufe0f" + "x" * 37, False), ("x", True), ("xx", False)]:
            harness.bridge.note_managed_write(data=data)
            assert harness.bridge.toolbar_has_to_wait is waits, data

    def test_the_toolbar_waits_where_a_row_may_be_full(self) -> None:
        """Terminals do not agree on the width of some emoji, and so on where the next character goes."""
        harness = Harness(columns=40)
        for data, waits in [("\u2764\ufe0f" + "x" * 30, False), ("x" * 8, True), ("x" * 8, False), ("\n", False)]:
            harness.bridge.note_managed_write(data=data)
            assert harness.bridge.toolbar_has_to_wait is waits

    def test_the_start_of_a_cursor_save_is_forgotten_with_the_line(self) -> None:
        """After a prompt or another program, a 7 is only a 7."""
        harness = Harness()
        harness.bridge.note_managed_write(data="A\x1b")
        harness.bridge.forget_unfinished_command_output()
        harness.bridge.note_managed_write(data="7")
        assert harness.bridge.toolbar_has_to_wait is False

    def test_a_bare_carriage_return_keeps_the_line_unfinished(self) -> None:
        harness = Harness()
        harness.bridge.note_managed_write(data="progress 50%")
        harness.bridge.note_managed_write(data="\r")
        assert harness.bridge.has_unfinished_command_output is True

    @pytest.mark.parametrize("control", ["\r", "\x1b[0m", "\x1b]\x07"])
    def test_output_with_many_control_sequences_is_examined_quickly(self, control) -> None:
        """The time taken goes up with the length of the output, and not with its square.

        This is the thread's own processor time, so a busy computer does not count against it.
        """
        harness = Harness()
        started = time.thread_time()
        harness.bridge.note_managed_write(data=control * 12_000 + "x")
        assert time.thread_time() - started < 0.25
        assert harness.bridge.has_unfinished_command_output is True

    def test_a_managed_write_can_supply_the_new_prompt_origin(self) -> None:
        """The layer that emitted the output is the one that knows where it ended."""
        harness = Harness()
        harness.render()
        harness.bridge.note_managed_write(prompt_anchor=7)
        assert harness.bridge.prompt_anchor == 7
        harness.clear()
        harness.resynchronize()
        assert "\x1b[7;1H" in harness.written()

    def test_a_resize_below_the_floor_and_back_reacquires_the_reservation(self) -> None:
        """A terminal shrunk below the two-row floor is released but still
        leased. When it grows back, a render must remeasure and reacquire, not give up because
        the geometry is momentarily gone."""
        harness = Harness(rows=24)
        harness.resize(2)
        assert harness.display.geometry is None
        assert harness.display.lease_depth == 1

        harness.size = Size(rows=24, columns=40)
        harness.bridge.reconfigure_if_resized()
        assert harness.display.is_reserved
        assert harness.display.geometry is not None
        assert harness.display.geometry.physical_rows == 24
        assert harness.bridge.needs_resynchronization is True

    def test_a_render_below_the_floor_holds_without_reacquiring(self) -> None:
        """While still too short, the remeasure keeps returning nothing rather than raising."""
        harness = Harness(rows=24)
        harness.resize(2)
        assert harness.display.geometry is None
        harness.bridge.reconfigure_if_resized()
        assert harness.display.geometry is None

    def test_recovery_refuses_an_anchor_outside_the_usable_region(self) -> None:
        """A shrunken terminal makes a remembered row point into the band."""
        harness = Harness(rows=24)
        harness.bridge.set_prompt_anchor(20)
        harness.resize(12)
        harness.bridge.note_geometry_change()
        harness.clear()
        harness.resynchronize()
        assert "\x1b[20;1H" not in harness.written()
        assert harness.bridge.prompt_anchor is None
        assert harness.bridge.needs_resynchronization is True

    def test_an_out_of_range_anchor_falls_back_when_the_terminal_cannot_report(self) -> None:
        harness = Harness(rows=24)
        harness.bridge.set_prompt_anchor(20)
        harness.resize(12)
        harness.backend.enable_cpr = False
        with pytest.raises(ReservedModeFailureError), set_app(harness.app):
            harness.bridge.resynchronize()

    def test_the_resynchronization_reason_is_reported(self) -> None:
        harness = Harness()
        assert harness.bridge.resynchronization_reason is None
        harness.bridge.require_resynchronization("a command wrote to the terminal")
        assert harness.bridge.resynchronization_reason == "a command wrote to the terminal"
        harness.resynchronize()
        assert harness.bridge.resynchronization_reason is None

    def test_a_write_from_inside_a_layout_callback_retires_the_frame(self) -> None:
        """The operations were recorded against a terminal that moved on mid-render, so the
        frame's generation no longer matches and it is not published."""

        def content() -> str:
            harness.bridge.note_managed_write()
            return "hello"

        harness = Harness(content=content)
        assert harness.prepare() is None
        assert harness.bridge.in_flight is None

    def test_a_cursor_report_is_validated_against_the_screen_when_released(self) -> None:
        """With no reservation the whole screen is usable, and the band no longer exists."""
        harness = Harness(rows=24)
        harness.display.release()
        harness.bridge.request_cursor_position()
        assert harness.bridge.report_cursor_row(24) is True
        assert harness.renderer._min_available_height == 24 - 24 + 1


class RetiringLock:
    """A lock that runs scheduled callbacks at the moments it is handed over.

    This stands in for another writer changing the terminal while a caller waits for it.
    Driving that with two real threads cannot say *where* the waiting thread had got to before
    the lock was released -- the interleaving these tests are about is the one where it is
    already past its own checks -- so the handover itself is the seam to inject at.

    Callbacks are scheduled per acquisition, in order, so an operation that takes the terminal
    more than once can be interrupted at the handover that matters. ``None`` skips one.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._schedule: deque[Any] = deque()

    def schedule(self, *callbacks: Any) -> None:
        """Queue one callback per upcoming acquisition."""
        self._schedule.extend(callbacks)

    def acquire(self, *args: Any, **kwargs: Any) -> bool:
        acquired = self._lock.acquire(*args, **kwargs)
        if self._schedule:
            callback = self._schedule.popleft()
            if callback is not None:
                callback()
        return acquired

    def release(self) -> None:
        self._lock.release()


class TestStaleOriginsAndRetiredFrames:
    def test_a_managed_write_without_an_origin_forgets_the_old_one(self) -> None:
        """The output moved the cursor, so the remembered row is stale."""
        harness = Harness()
        harness.render()
        assert harness.bridge.prompt_anchor == 1
        harness.bridge.note_managed_write()
        assert harness.bridge.prompt_anchor is None

        harness.clear()
        harness.resynchronize()
        written = harness.written()
        # Recovery re-establishes the origin from the terminal rather than the forgotten row:
        # it asks for a cursor report and does not home to the row the output moved past.
        assert "\x1b[1;1H" not in written
        assert "\x1b[6n" in written
        assert harness.bridge.prompt_anchor is None

    def test_a_frame_prepared_after_emission_stopped_is_not_published(self) -> None:
        """Stopping is not the same state as owing a recovery."""

        def content() -> str:
            harness.bridge.stop_reserved_emission(OSError("terminal went away"))
            return "hello"

        harness = Harness(content=content)
        assert harness.prepare() is None
        assert harness.bridge.in_flight is None
        assert harness.bridge.reserved_emission_stopped is True

    def test_a_frame_retired_while_the_commit_waits_is_not_emitted(self) -> None:
        """Whether a frame has been retired is only known for sure once the lock is held."""
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        prepared = harness.prepare()
        assert prepared is not None
        harness.clear()

        handover.schedule(lambda: harness.bridge.require_resynchronization("another writer"))
        assert harness.bridge.commit(prepared) is False
        assert harness.written() == ""
        assert harness.bridge.needs_resynchronization is True

    def test_recovery_uses_the_origin_it_finds_after_taking_the_terminal(self) -> None:
        """An origin read before the wait is that of a terminal which someone else was writing to."""
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        harness.bridge.set_prompt_anchor(1)
        harness.clear()

        handover.schedule(lambda: harness.bridge.note_managed_write(prompt_anchor=7))
        harness.resynchronize()

        written = harness.written()
        assert "\x1b[7;1H" in written
        assert "\x1b[1;1H" not in written
        assert harness.renderer._min_available_height == 23 - 7 + 1
        assert harness.bridge.needs_resynchronization is False

    def test_recovery_completes_before_the_terminal_is_released(self) -> None:
        """Whoever takes the terminal next must not find a recovery still owed."""
        seen: list[bool] = []
        harness = Harness()
        original = harness.bridge._initialize_renderer

        def watched(origin: int) -> None:
            original(origin)
            seen.append(harness.bridge.needs_resynchronization)

        harness.bridge._initialize_renderer = watched  # type: ignore[method-assign]
        harness.bridge.require_resynchronization("test")
        harness.resynchronize()
        assert seen == [False]

    def test_a_cursor_report_invalidated_by_managed_output_is_rejected(self) -> None:
        """The write moved the cursor whose place the terminal had been asked for."""
        harness = Harness()
        harness.bridge.request_cursor_position()
        harness.bridge.note_managed_write(prompt_anchor=7)
        assert harness.bridge.report_cursor_row(4) is False
        assert harness.bridge.prompt_anchor == 7
        assert harness.renderer._min_available_height == 0

    def test_replies_still_correlate_by_order_after_one_is_invalidated(self) -> None:
        """Rejecting a reply must not desynchronize the queue behind it."""
        harness = Harness()
        harness.bridge.request_cursor_position()
        harness.bridge.note_managed_write(prompt_anchor=7)
        harness.bridge.request_cursor_position()

        assert harness.bridge.report_cursor_row(4) is False
        assert harness.bridge.report_cursor_row(5) is True
        assert harness.bridge.prompt_anchor == 5
        assert harness.renderer._min_available_height == 23 - 5 + 1

    def test_a_reply_cannot_overtake_a_write_that_lands_while_it_waits(self) -> None:
        """Accepting a reply and recording the origin it gives must be one step."""
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        harness.bridge.request_cursor_position()

        handover.schedule(lambda: harness.bridge.note_managed_write(prompt_anchor=7))
        assert harness.bridge.report_cursor_row(4) is False
        assert harness.bridge.prompt_anchor == 7

    def test_a_request_records_the_terminal_it_was_actually_sent_to(self) -> None:
        """A write during acquisition must not make the reply to a later request look stale."""
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))

        handover.schedule(lambda: harness.bridge.note_managed_write(prompt_anchor=7))
        assert harness.bridge.request_cursor_position() is True
        # The request went out after that write, so its reply describes the current terminal.
        assert harness.bridge.report_cursor_row(4) is True
        assert harness.bridge.prompt_anchor == 4

    def test_recovery_that_finds_emission_stopped_writes_nothing(self) -> None:
        """Rendering can be abandoned while recovery waits for the terminal."""
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        harness.bridge.require_resynchronization("test")
        harness.clear()

        handover.schedule(lambda: harness.bridge.stop_reserved_emission(OSError("terminal went away")))
        with pytest.raises(ReservedModeFailureError):
            harness.resynchronize()
        assert harness.written() == ""
        assert harness.bridge.needs_resynchronization is True

    def test_an_unknown_origin_request_that_finds_emission_stopped_writes_nothing(self) -> None:
        """Rendering can also be abandoned between the two times recovery takes the terminal.

        Recovery without an anchor releases the terminal and asks for it again to send the
        cursor request. Emission can be given up in between, and the request would otherwise
        write into a terminal nothing may emit to any more.
        """
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("test")
        harness.clear()

        # Skip recovery's own transaction; abandon emission as the request takes the terminal.
        handover.schedule(None, lambda: harness.bridge.stop_reserved_emission(OSError("terminal went away")))
        harness.resynchronize()

        assert harness.bridge.reserved_emission_stopped is True
        assert harness.written() == ""
        # Nothing was queued either: a reply now would be answering a request never made.
        assert harness.bridge.report_cursor_row(4) is False

    def test_a_frame_is_not_published_over_an_abandonment(self) -> None:
        """Checking and publishing must be one step, or one overwrites the other."""
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        # Skip the preflight acquisition; abandon emission as the publication takes the lock.
        handover.schedule(None, lambda: harness.bridge.stop_reserved_emission(OSError("terminal went away")))

        assert harness.prepare() is None
        assert harness.bridge.in_flight is None

    def test_a_frame_in_flight_while_emission_is_abandoned_is_not_committed(self) -> None:
        """Retirement alone cannot carry this: a publication can overwrite a retirement.

        The state is built directly because that is the point -- commit must reject a frame
        that is in flight while emission is abandoned, whatever sequence produced that pair,
        rather than trusting that nothing can produce it.
        """
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        harness.bridge._in_flight = prepared
        harness.clear()

        assert harness.bridge.commit(prepared) is False
        assert harness.written() == ""

    def test_a_frame_in_flight_while_recovery_is_owed_is_not_committed(self) -> None:
        harness = Harness()
        prepared = harness.prepare()
        assert prepared is not None
        harness.bridge.require_resynchronization("another writer")
        harness.bridge._in_flight = prepared
        harness.clear()

        assert harness.bridge.commit(prepared) is False
        assert harness.written() == ""


class RecordingTtyStream(TtyStringIO):
    """A terminal that records the transaction each write ran in."""

    def __init__(self) -> None:
        super().__init__()
        self.transactions: list[Any] = []

    def write(self, text: str) -> int:
        self.transactions.append(current_transaction())
        return super().write(text)


class TestRenderInterception:
    """Once bound, prompt-toolkit's own renders go through prepare and commit."""

    def bound(self, content: Any = "hello") -> Harness:
        """Build a harness whose renderer is intercepted by the bridge."""
        harness = Harness(content=content)
        harness.stream_recorder = RecordingTtyStream()
        harness.backend.stdout = harness.stream_recorder
        harness.bridge.bind(harness.app)
        return harness

    def test_a_render_reaches_the_terminal(self) -> None:
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert "hello" in harness.stream_recorder.getvalue()

    def test_a_render_is_emitted_inside_a_terminal_transaction(self) -> None:
        """This is the whole point: renders serialize against paints and command output."""
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.stream_recorder.transactions
        assert all(state is not None for state in harness.stream_recorder.transactions)

    def test_layout_callbacks_still_run_outside_the_transaction(self) -> None:
        seen: list[object] = []

        def content() -> str:
            seen.append(current_transaction())
            return "hello"

        harness = self.bound(content=content)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert seen
        assert all(state is None for state in seen)

    def test_the_frame_is_committed_rather_than_left_in_flight(self) -> None:
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.bridge.in_flight is None
        assert harness.bridge.can_dispatch_input is True

    def test_preparation_does_not_re_enter_the_interception(self) -> None:
        """The recorded render has to be upstream's, not the wrapper calling itself."""
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        # A recursive wrapper would never terminate; reaching here with output proves it did.
        assert "hello" in harness.stream_recorder.getvalue()

    def test_a_render_owed_recovery_recovers_first(self) -> None:
        harness = self.bound()
        harness.bridge.set_prompt_anchor(3)
        harness.bridge.require_resynchronization("a command wrote")
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.bridge.needs_resynchronization is False
        assert "\x1b[3;1H" in harness.stream_recorder.getvalue()

    def test_a_render_with_no_known_origin_asks_and_waits(self) -> None:
        """Recovery cannot finish without an origin, so this frame is not drawn."""
        harness = self.bound()
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("a command wrote")
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert "\x1b[6n" in harness.stream_recorder.getvalue()
        assert harness.bridge.needs_resynchronization is True

    def test_a_render_whose_recovery_cannot_finish_stops_emission_instead_of_raising(self) -> None:
        """Raised out of a render, the failure would climb through upstream's redraw and end
        the application. It is an abandonment like any other: the owner is told, and nothing
        is drawn from a guessed origin."""
        harness = self.bound()
        stopped: list[BaseException] = []
        harness.bridge.set_emission_stopped_handler(stopped.append)
        harness.bridge.forget_prompt_anchor()
        harness.backend.enable_cpr = False
        harness.bridge.require_resynchronization("a command wrote")
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert [type(error) for error in stopped] == [ReservedModeFailureError]
        assert harness.bridge.reserved_emission_stopped is True
        assert harness.stream_recorder.getvalue() == ""

    def test_a_suppressed_render_paints_the_toolbar_and_emits_no_frame(self) -> None:
        """While the command display owns the terminal, a render draws nothing of its own."""
        harness = self.bound()
        committed: list[bool] = []
        harness.bridge.set_frame_committed_handler(lambda: committed.append(True))
        harness.bridge.set_render_suppressed(True)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert "hello" not in harness.stream_recorder.getvalue()
        assert committed == [True]
        assert harness.bridge.in_flight is None

    def test_a_render_reinstalls_the_region_after_a_resize(self) -> None:
        """The size poll is blinded by the adapter, so the remeasure happens on the render."""
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        harness.size = Size(rows=12, columns=40)
        harness.stream_recorder.truncate(0), harness.stream_recorder.seek(0)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        # The region is reinstalled for the new height and recovery is owed for the reflow.
        assert "\x1b[1;11r" in harness.stream_recorder.getvalue()
        assert harness.display.geometry is not None
        assert harness.display.geometry.physical_rows == 12

    @pytest.mark.parametrize(
        ("suppressed", "written", "fresh"),
        [
            # A command has the terminal, and its last line ended: the cursor is at the start
            # of a row it has written nothing on, which may be the old band's.
            (True, ["one\n"], True),
            (True, ["one\n", "\x1b[0m"], True),
            (True, ["one\n", "\x1b[?25h\x1b[K"], True),
            # It has gone back to rows which it wrote before, and a line which ends there moves on to another.
            (True, ["one\ntwo\n\x1b[2A"], False),
            (True, ["one\ntwo\n", "\x1b[2", "A"], False),
            (True, ["one\ntwo\n\x1b[2A", "new\n"], False),
            (True, ["one\ntwo\n\x1b[Hnew\n"], False),
            (True, ["one\ntwo\n\x1bM\x1bMnew\n"], False),
            # One row up is the last which it wrote on, and the one after that is as empty as before.
            (True, ["one\ntwo\n\x1bMnew\n"], True),
            # The line is still in progress, so the cursor's row is the command's.
            (True, ["one\n", "two"], False),
            # Nothing is known of where the cursor is: no output yet, or a guest has had it.
            (True, [], False),
            (True, ["one\n", None], False),
            # A prompt has the terminal. Its rows are its own to redraw.
            (False, ["one\n"], False),
        ],
    )
    def test_a_resize_says_whether_output_has_just_moved_on_to_the_cursor_s_row(self, suppressed, written, fresh) -> None:
        """A terminal drops the scroll region when it is resized, and output then runs on to the band."""
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        harness.bridge.set_render_suppressed(suppressed)
        for data in written:
            if data is None:
                harness.bridge.forget_unfinished_command_output()
            else:
                harness.bridge.note_managed_write(data=data)
        asked: list[bool] = []
        reconfigure = harness.display.reconfigure

        def record(*, cursor_row_is_fresh: bool = False) -> bool:
            asked.append(cursor_row_is_fresh)
            return reconfigure(cursor_row_is_fresh=cursor_row_is_fresh)

        harness.display.reconfigure = record  # type: ignore[method-assign]
        harness.size = Size(rows=30, columns=80)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert asked == [fresh]
        assert harness.display.geometry is not None
        assert harness.display.geometry.physical_rows == 30

    def test_a_display_which_starts_does_not_take_the_cursor_s_row_for_a_fresh_one(self) -> None:
        """What was printed while no display ran is not known of, and a fresh row is erased in a resize."""
        harness = self.bound()
        harness.bridge.set_render_suppressed(True)
        harness.bridge.note_managed_write(data="output\n")
        harness.bridge.await_cursor_column()
        with mock.patch.object(harness.display, "reconfigure", wraps=harness.display.reconfigure) as reconfigure:
            harness.size = Size(rows=30, columns=80)
            harness.bridge.reconfigure_if_resized()
        reconfigure.assert_called_once_with(cursor_row_is_fresh=False)

    @pytest.mark.parametrize(
        ("written", "fresh"),
        [
            # Up to a row which has been written on, and down again
            (["one\ntwo\n", "\x1b[2A", "ONE\n"], False),
            (["one\ntwo\n", "\x1b[2A", "ONE\n", "TWO\n"], True),
            (["one\ntwo\n", "\x1b[2AONE\nTWO\n"], True),
            (["one\n", "\x1b[AONE\ntwo"], False),
            (["one\ntwo", "\x1b[A", "ONE\n"], False),
            (["one\ntwo", "\x1b[1A", "ONE\n", "\n"], True),
            (["one\ntwo\n", "\x1bM\x1b[1F", "\n"], False),
            (["one\ntwo\n", "\x1bM\x1b[1F", "\n\n"], True),
            # A progress display which is drawn over itself again and again, and what is logged after it
            (["1\n2", *["\r\x1b[2K\x1b[1A\x1b[2K1\n2"] * 50, "\n"], True),
            # Anywhere at all, so that any row of the screen can be below
            (["\x1b[2J\x1b[H", "one\n"], False),
            (["\x1b[2J\x1b[H", *["line\n"] * 23], False),
            (["\x1b[2J\x1b[H", *["line\n"] * 24], True),
            (["\x1b8", "line\n" * 24], True),
        ],
    )
    def test_a_row_is_fresh_again_below_all_which_the_command_went_back_to(self, written, fresh) -> None:
        harness = self.bound()
        harness.bridge.set_render_suppressed(True)
        for data in written:
            harness.bridge.note_managed_write(data=data)
        with mock.patch.object(harness.display, "reconfigure", wraps=harness.display.reconfigure) as reconfigure:
            harness.size = Size(rows=30, columns=80)
            harness.bridge.reconfigure_if_resized()
        reconfigure.assert_called_once_with(cursor_row_is_fresh=fresh)

    def test_a_row_can_be_fresh_again_once_a_prompt_has_been_drawn(self) -> None:
        """It clears what is below it, which is where the cursor of the command before had been."""
        harness = self.bound()
        harness.bridge.note_managed_write(data="one\ntwo\n\x1b[2A")
        harness.bridge.finish_command_output()
        harness.bridge.set_render_suppressed(True)
        harness.bridge.note_managed_write(data="output\n")
        with mock.patch.object(harness.display, "reconfigure", wraps=harness.display.reconfigure) as reconfigure:
            harness.size = Size(rows=30, columns=80)
            harness.bridge.reconfigure_if_resized()
        reconfigure.assert_called_once_with(cursor_row_is_fresh=True)

    def test_a_suppressed_render_serves_the_redraw_which_asked_for_it(self) -> None:
        """What is written while the toolbar is drawn asks for another, or the toolbar would stay as it is."""
        redraws: list[int] = []
        harness = self.bound()
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))
        harness.bridge.set_render_suppressed(True)
        harness.bridge.note_managed_write(data="output\n")
        assert len(redraws) == 1
        harness.bridge.set_frame_committed_handler(lambda: harness.bridge.note_managed_write(data="more\n"))
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert len(redraws) == 2

    def test_what_the_toolbar_s_callback_prints_does_not_ask_for_another_redraw(self) -> None:
        """The callback would be called for that again, and print again, for as long as a command runs."""
        redraws: list[int] = []
        harness = self.bound()
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))
        harness.bridge.set_render_suppressed(True)
        with harness.bridge.evaluating_content():
            harness.bridge.note_managed_write(data="debug\n")
        assert redraws == []
        harness.bridge.note_managed_write(data="output\n")
        assert redraws == [1]

    def test_output_while_a_prompt_waits_for_the_cursor_s_position_does_not_ask_again(self) -> None:
        """A thread which prints a lot would have the terminal send as many replies, all but the last out of date."""
        harness = self.bound()
        redraws: list[int] = []
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("test")
        for _ in range(5):
            harness.bridge.note_managed_write(data="output\n")
            with set_app(harness.app):
                harness.renderer.render(harness.app, harness.app.layout)
        assert harness.bridge.needs_resynchronization is True
        assert len(redraws) == 1

    def test_a_suppressed_render_below_the_floor_is_a_no_op(self) -> None:
        """With no reservation there is nothing to remeasure and nothing of its own to draw."""
        harness = self.bound()
        harness.display.release()
        assert harness.display.geometry is None
        harness.bridge.set_render_suppressed(True)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.bridge.in_flight is None

    def test_a_render_whose_commit_is_refused_asks_for_another(self) -> None:
        """A frame that cannot commit -- the terminal moved between prepare and commit -- is
        not drawn, and a redraw is requested so a fresh frame follows."""
        harness = self.bound()
        harness.bridge.commit = lambda prepared: False  # type: ignore[method-assign]
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.bridge.redraw_pending is True

    @pytest.mark.parametrize("operation", ["erase", "clear"])
    def test_a_real_erase_forgets_unfinished_output(self, operation) -> None:
        """After the screen is erased there is no line in progress at the cursor."""
        harness = self.bound()
        # clear() asks for a cursor report through the event loop, which this harness lacks.
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        harness.bridge.note_managed_write(data="PARTIAL")
        assert harness.bridge.has_unfinished_command_output is True
        with set_app(harness.app):
            getattr(harness.renderer, operation)()
        assert harness.bridge.has_unfinished_command_output is False

    def test_a_suppressed_resize_erase_keeps_the_unfinished_verdict(self) -> None:
        """The suppressed path skips the erase to keep the line, so the verdict stands."""
        harness = self.bound()
        harness.bridge.note_managed_write(data="PARTIAL")
        harness.bridge.set_render_suppressed(True)
        with set_app(harness.app):
            harness.renderer.erase()
        assert harness.bridge.has_unfinished_command_output is True

    def test_an_erase_is_emitted_inside_a_transaction(self) -> None:
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            harness.stream_recorder.transactions.clear()
            harness.renderer.erase()
        assert harness.stream_recorder.transactions
        assert all(state is not None for state in harness.stream_recorder.transactions)

    def test_an_erase_leaves_recovery_owed(self) -> None:
        """It moved the cursor and cleared the screen below it; nothing may diff against that."""
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            harness.renderer.erase()
        assert harness.bridge.needs_resynchronization is True

    def test_binding_can_be_undone(self) -> None:
        harness = Harness()
        original_render = harness.renderer.render
        original_erase = harness.renderer.erase
        harness.bridge.bind(harness.app)
        assert harness.renderer.render is not original_render
        harness.bridge.unbind()
        assert harness.renderer.render == original_render
        assert harness.renderer.erase == original_erase

    def test_unbinding_twice_is_harmless(self) -> None:
        harness = Harness()
        harness.bridge.bind(harness.app)
        harness.bridge.unbind()
        harness.bridge.unbind()

    def test_a_stale_frame_emits_nothing_and_asks_for_another(self) -> None:
        """A command write during preparation retires the frame; the redraw is rescheduled."""
        redraws: list[int] = []
        harness = self.bound(content=lambda: harness.bridge.note_managed_write() or "hello")
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.stream_recorder.getvalue() == ""
        assert redraws

    @pytest.mark.parametrize("full_screen", [False, True])
    def test_a_frame_dropped_while_it_was_prepared_is_not_the_next_baseline(self, full_screen) -> None:
        """A write which lands while a frame is prepared drops the frame, and what it drew too.

        The renderer has taken the dropped frame as its last screen by then, and its cursor
        as where the cursor is. Diffed against that, the frame prepared next finds nothing to
        draw, and the terminal goes on showing the frame before.
        """
        frame: list[Any] = ["hello"]
        write_lands = [False]

        def content() -> Any:
            if write_lands[0]:
                write_lands[0] = False
                harness.bridge.note_managed_write()
            return frame[0]

        harness = self.bound(content=content)
        harness.app.full_screen = harness.renderer.full_screen = full_screen

        def render() -> str:
            # The control keeps its content until the application counts another render.
            harness.app.render_counter += 1
            harness.stream_recorder.truncate(0)
            harness.stream_recorder.seek(0)
            harness.renderer.render(harness.app, harness.app.layout)
            return harness.stream_recorder.getvalue()

        with set_app(harness.app):
            assert "hello" in render()
            committed = (harness.renderer._last_screen, harness.renderer._cursor_pos)

            # No character in common with the frame before, so all of it has to be drawn.
            frame[0] = [("", "WORLD\n"), ("[SetCursorPosition]", ""), ("", "SECOND")]
            write_lands[0] = True
            assert render() == ""
            assert harness.renderer._last_screen is committed[0]
            assert harness.renderer._cursor_pos == committed[1]

            emitted = render()
        assert "WORLD" in emitted
        assert "SECOND" in emitted
        assert harness.renderer._cursor_pos == Point(x=0, y=1)
        harness.bridge.unbind()

    @pytest.mark.parametrize("full_screen", [False, True])
    def test_a_frame_dropped_before_it_was_emitted_leaves_the_cursor_where_it_was(self, full_screen) -> None:
        """A write which lands after a frame is prepared, and before it is emitted, drops it too.

        The renderer has taken the frame's cursor as where the cursor is by then. The frame
        prepared next would move from there, and be drawn that far from where it belongs.
        """
        frame: list[Any] = ["hello"]
        harness = self.bound(content=lambda: frame[0])
        harness.app.full_screen = harness.renderer.full_screen = full_screen

        def render() -> str:
            # The control keeps its content until the application counts another render.
            harness.app.render_counter += 1
            harness.stream_recorder.truncate(0)
            harness.stream_recorder.seek(0)
            harness.renderer.render(harness.app, harness.app.layout)
            return harness.stream_recorder.getvalue()

        with set_app(harness.app):
            assert "hello" in render()
            committed = (harness.renderer._last_screen, harness.renderer._cursor_pos)

            # This frame leaves the cursor a row below where the one before left it.
            frame[0] = [("", "WORLD\n"), ("[SetCursorPosition]", ""), ("", "SECOND")]
            harness.app.render_counter += 1
            harness.stream_recorder.truncate(0)
            harness.stream_recorder.seek(0)
            prepared = harness.bridge.prepare(harness.app)
            assert prepared is not None
            assert harness.renderer._cursor_pos != committed[1]
            harness.bridge.note_managed_write()
            assert harness.bridge.commit(prepared) is False
            assert harness.stream_recorder.getvalue() == ""
            assert harness.renderer._last_screen is committed[0]
            assert harness.renderer._cursor_pos == committed[1]

            emitted = render()
        # Drawn from the row the cursor is on, not from one below it.
        assert "\x1b[A" not in emitted
        assert "WORLD" in emitted
        assert "SECOND" in emitted
        assert harness.renderer._cursor_pos == Point(x=0, y=1)
        harness.bridge.unbind()

    def test_a_frame_which_fails_after_command_output_asks_for_another(self) -> None:
        """A redraw requested before a frame began must not swallow the retry that frame needs.

        Command output requests a redraw which stays pending until a frame commits, and the
        command display's frames never do. The pager's first frame cannot be prepared -- it
        enters the alternate screen -- and relies on being asked for again. Dropped as a
        duplicate of the request already pending, the retry never came and the pager stayed
        blank until a key or a refresh timer caused another frame.
        """
        redraws: list[int] = []
        interruptions = [1]

        def content() -> str:
            if interruptions:
                interruptions.pop()
                harness.bridge.require_resynchronization("another program had the terminal")
            return "hello"

        harness = self.bound(content=content)
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))
        harness.bridge.note_managed_write()
        assert redraws == [1]
        assert harness.bridge.redraw_pending is True

        # The scheduled redraw runs, and fails to prepare its frame.
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.stream_recorder.getvalue() == ""
        assert redraws == [1, 1]
        harness.bridge.unbind()

    def test_a_layout_which_raises_does_so_out_of_the_render(self) -> None:
        """Its error leaves the renderer as it does without a bridge, and asks for no other frame."""
        redraws: list[int] = []

        def content() -> str:
            raise RuntimeError("never renders")

        harness = self.bound(content=content)
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))
        with set_app(harness.app), pytest.raises(RuntimeError, match="never renders"):
            harness.renderer.render(harness.app, harness.app.layout)
        assert redraws == []
        assert harness.stream_recorder.getvalue() == ""
        harness.bridge.unbind()

    def test_the_last_frame_of_a_full_screen_application_is_not_drawn(self) -> None:
        """Nothing of it would be left, and leaving the alternate screen is not for a frame to do."""
        harness = self.bound()
        harness.app.full_screen = harness.renderer.full_screen = True
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            assert harness.renderer._in_alternate_screen is True
            harness.stream_recorder.truncate(0)
            harness.renderer.render(harness.app, harness.app.layout, is_done=True)
            assert harness.stream_recorder.getvalue() == ""
            harness.renderer.reset()
        assert "\x1b[?1049l" in harness.stream_recorder.getvalue()
        harness.bridge.unbind()

    def test_a_full_screen_frame_enters_the_alternate_screen_as_it_is_emitted(self) -> None:
        """The switch and the frame drawn after it reach the terminal together, and once."""
        harness = self.bound()
        harness.app.full_screen = harness.renderer.full_screen = True
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            harness.renderer.render(harness.app, harness.app.layout)
        emitted = harness.stream_recorder.getvalue()
        assert emitted.count("\x1b[?1049h") == 1
        assert emitted.index("\x1b[?1049h") < emitted.index("hello")
        assert harness.renderer._in_alternate_screen is True
        harness.bridge.unbind()

    @pytest.mark.parametrize("fault", ["retired", "raised"])
    def test_a_full_screen_frame_which_is_not_emitted_has_not_switched_screens(self, fault) -> None:
        """The renderer notes the switch while the frame is prepared. A frame dropped must undo that.

        Otherwise the frame prepared next believes the terminal is already on the alternate
        screen, and is drawn over the main one.
        """
        faults = [fault]

        def content() -> str:
            if faults:
                if faults.pop() == "raised":
                    raise RuntimeError("cannot be prepared this time")
                harness.bridge.note_managed_write()
            return "hello"

        harness = self.bound(content=content)
        harness.app.full_screen = harness.renderer.full_screen = True
        with set_app(harness.app):
            with pytest.raises(RuntimeError) if fault == "raised" else nullcontext():
                harness.renderer.render(harness.app, harness.app.layout)
            assert harness.stream_recorder.getvalue() == ""
            assert harness.renderer._in_alternate_screen is False

            if fault == "raised":
                harness.resynchronize()
            harness.renderer.render(harness.app, harness.app.layout)
        emitted = harness.stream_recorder.getvalue()
        assert emitted.count("\x1b[?1049h") == 1
        assert emitted.index("\x1b[?1049h") < emitted.index("hello")
        assert harness.renderer._in_alternate_screen is True
        harness.bridge.unbind()

    def test_binding_twice_keeps_the_first_interception(self) -> None:
        """A second bind would save the wrapper as the original and never unwind."""
        harness = self.bound()
        wrapper = harness.renderer.render
        harness.bridge.bind(harness.app)
        assert harness.renderer.render == wrapper
        harness.bridge.unbind()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.bridge.in_flight is None

    def test_compatibility_rendering_follows_the_release(self) -> None:
        """The fallback is upstream's own renderer -- reached by unbinding, not by calling it."""
        harness = self.bound()
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.stream_recorder.getvalue() == ""

        # What the owner does on release: give the rows back, then unbind.
        harness.display.release()
        harness.bridge.unbind()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert "hello" in harness.stream_recorder.getvalue()
        assert all(state is None for state in harness.stream_recorder.transactions)

    def test_a_frame_that_cannot_be_prepared_asks_for_another(self) -> None:
        redraws: list[int] = []
        harness = self.bound()
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))
        with set_app(harness.app):
            prepared = harness.bridge.prepare(harness.app)
            assert prepared is not None
            # A frame is already in flight, so the intercepted render cannot prepare one.
            harness.renderer.render(harness.app, harness.app.layout)
        assert redraws

    def test_a_frame_that_cannot_commit_asks_for_another(self) -> None:
        """Retired between preparing and committing: nothing is emitted, a redraw is asked for."""
        redraws: list[int] = []
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        harness.stream_recorder = RecordingTtyStream()
        harness.backend.stdout = harness.stream_recorder
        harness.bridge.bind(harness.app)
        harness.bridge.set_redraw_scheduler(lambda: redraws.append(1))

        # Preflight and publish take the terminal first; the third acquisition is the commit.
        handover.schedule(None, None, harness.bridge.note_owner_change)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)

        assert harness.stream_recorder.getvalue() == ""
        assert redraws

    def test_a_clear_is_emitted_inside_a_transaction_and_invalidates(self) -> None:
        harness = self.bound()
        # Upstream's clear() ends by scheduling a cursor-position request on the event loop,
        # which only exists while the application is running. The wrapper is what is under
        # test here, not that scheduling.
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            harness.stream_recorder.transactions.clear()
            harness.renderer.clear()
        assert harness.stream_recorder.transactions
        assert all(state is not None for state in harness.stream_recorder.transactions)
        assert harness.bridge.needs_resynchronization is True


class AlwaysFailingTtyStream(TtyStringIO):
    """A terminal that has gone away, having possibly emitted something first."""

    def write(self, text: str) -> int:
        super().write(text[:4])
        raise OSError("terminal went away")


class TestAbandonedRenderingAndClearedScreens:
    def bound(self, content: Any = "hello") -> Harness:
        """Build a harness whose renderer is intercepted by the bridge."""
        harness = Harness(content=content)
        harness.stream_recorder = RecordingTtyStream()
        harness.backend.stdout = harness.stream_recorder
        harness.bridge.bind(harness.app)
        return harness

    def test_abandoned_emission_renders_nothing_until_the_owner_releases(self) -> None:
        """Legacy rendering starts once the rows are released, not before."""
        harness = self.bound()
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert harness.stream_recorder.getvalue() == ""
        assert harness.display.is_reserved is True

    def test_abandoning_emission_tells_the_owner_to_release(self) -> None:
        released: list[BaseException] = []
        harness = self.bound()
        harness.bridge.set_emission_stopped_handler(released.append)
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        assert [str(error) for error in released] == ["terminal went away"]

    def test_a_failed_erase_still_invalidates(self) -> None:
        """It can have written something before it raised, and moved the cursor."""
        harness = self.bound()
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        harness.backend.stdout = AlwaysFailingTtyStream()

        with pytest.raises(OSError, match="terminal went away"), set_app(harness.app):
            harness.renderer.erase()
        assert harness.bridge.needs_resynchronization is True

    def test_a_failed_clear_still_invalidates(self) -> None:
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        harness.backend.stdout = AlwaysFailingTtyStream()

        with pytest.raises(OSError, match="terminal went away"), set_app(harness.app):
            harness.renderer.clear()
        assert harness.bridge.needs_resynchronization is True

    def test_clearing_forgets_where_the_prompt_was(self) -> None:
        """The clear moves the cursor, so the remembered row is no longer where it is."""
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        harness.bridge.set_prompt_anchor(7)
        with set_app(harness.app):
            harness.renderer.clear()
        assert harness.bridge.prompt_anchor is None

        harness.clear()
        harness.stream_recorder.truncate(0)
        harness.stream_recorder.seek(0)
        harness.resynchronize()
        assert "\x1b[7;1H" not in harness.stream_recorder.getvalue()

    def test_clearing_discards_outstanding_cursor_reports(self) -> None:
        """A reply describing the screen before the clear must not establish an origin."""
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        harness.bridge.request_cursor_position()
        with set_app(harness.app):
            harness.renderer.clear()
        assert harness.bridge.report_cursor_row(4) is False
        assert harness.bridge.prompt_anchor is None

    def test_unbinding_leaves_a_newer_method_alone(self) -> None:
        """Putting the original back regardless would discard whatever has replaced ours."""
        harness = self.bound()
        replacement = lambda *args, **kwargs: None  # noqa: E731
        harness.renderer.render = replacement  # type: ignore[method-assign]
        harness.bridge.unbind()
        assert harness.renderer.render is replacement

    def test_unbinding_restores_the_methods_that_are_still_ours(self) -> None:
        harness = Harness()
        original_erase = harness.renderer.erase
        harness.bridge.bind(harness.app)
        replacement = lambda *args, **kwargs: None  # noqa: E731
        harness.renderer.render = replacement  # type: ignore[method-assign]
        harness.bridge.unbind()
        assert harness.renderer.render is replacement
        assert harness.renderer.erase == original_erase

    def test_abandoning_emission_twice_notifies_once(self) -> None:
        """The owner releases once; telling it again would release a reservation it re-took."""
        released: list[BaseException] = []
        harness = self.bound()
        harness.bridge.set_emission_stopped_handler(released.append)
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        harness.bridge.stop_reserved_emission(OSError("and again"))
        assert [str(error) for error in released] == ["terminal went away"]

    def test_a_failed_cleanup_tells_the_owner_to_release(self) -> None:
        """Not only a call to stop: a cleanup which fails abandons reserved rendering as well."""
        released: list[BaseException] = []
        harness = self.bound()
        harness.bridge.set_emission_stopped_handler(released.append)

        prepared = harness.bridge.prepare(harness.app)
        assert prepared is not None
        harness.backend.stdout = AlwaysFailingTtyStream()
        assert harness.bridge.commit(prepared) is False

        assert harness.bridge.reserved_emission_stopped is True
        assert [type(error) for error in released] == [OSError]

    @pytest.mark.parametrize("operation", ["clear", "erase"])
    def test_a_reply_in_transit_when_the_screen_cleared_is_not_reused(self, operation) -> None:
        """If its request were forgotten, the reply would answer the next request instead."""
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        harness.bridge.set_prompt_anchor(7)

        harness.bridge.request_cursor_position()  # request A, about the pre-clear screen
        with set_app(harness.app):
            getattr(harness.renderer, operation)()
        assert harness.bridge.prompt_anchor is None
        harness.bridge.request_cursor_position()  # request B, about the cleared screen

        # Reply A arrives late. It describes the screen before the clear.
        assert harness.bridge.report_cursor_row(9) is False
        assert harness.bridge.prompt_anchor is None

        # Reply B is the one that establishes the origin.
        assert harness.bridge.report_cursor_row(4) is True
        assert harness.bridge.prompt_anchor == 4

    def test_the_renderers_own_bookkeeping_is_settled_for_each_stale_reply(self) -> None:
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        harness.bridge.request_cursor_position()
        pending: Future[None] = Future()
        harness.renderer._waiting_for_cpr_futures.append(pending)
        with set_app(harness.app):
            harness.renderer.clear()

        assert harness.bridge.report_cursor_row(9) is False
        assert pending.done() is True


class TestCursorReportInterception:
    """Upstream asks for and receives cursor reports itself; both go through the bridge."""

    @pytest.fixture(autouse=True)
    def _event_loop(self) -> Any:
        """Upstream builds an asyncio Future per request, which needs a loop to attach to.

        In life that loop is the application's. Here there is no application running, so one
        is provided for the duration rather than the request path being stubbed out -- the
        bookkeeping under test is exactly what that Future is part of.
        """
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            yield
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    def bound(self) -> Harness:
        harness = Harness()
        harness.stream_recorder = RecordingTtyStream()
        harness.backend.stdout = harness.stream_recorder
        # As it is once a reply has been seen. Left unknown, upstream schedules a timeout task
        # on the event loop, which exists only while the application is running.
        harness.renderer.cpr_support = CPR_Support.SUPPORTED
        harness.bridge.bind(harness.app)
        return harness

    def test_an_upstream_request_is_recorded(self) -> None:
        """Unrecorded, its reply would arrive uncorrelated and be thrown away."""
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position()
        assert "\x1b[6n" in harness.stream_recorder.getvalue()
        assert harness.bridge.report_cursor_row(4) is True
        assert harness.renderer._min_available_height == 23 - 4 + 1

    def test_a_reply_delivered_by_upstream_is_validated(self) -> None:
        """A row in the band must not set a height at all."""
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position()
        harness.renderer.report_absolute_cursor_row(24)
        assert harness.renderer._min_available_height == 0
        assert harness.bridge.needs_resynchronization is True

    def test_a_valid_reply_delivered_by_upstream_is_used(self) -> None:
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position()
        harness.renderer.report_absolute_cursor_row(6)
        assert harness.renderer._min_available_height == 23 - 6 + 1
        assert harness.bridge.prompt_anchor == 6

    def test_a_request_that_emitted_nothing_is_not_recorded(self) -> None:
        """On a terminal that does not answer there is no reply to wait for."""
        harness = self.bound()
        harness.renderer.cpr_support = CPR_Support.NOT_SUPPORTED
        harness.renderer.request_absolute_cursor_position()
        # Nothing outstanding, so a reply now would be answering a question never asked.
        assert harness.bridge.report_cursor_row(4) is False

    def test_reporting_does_not_re_enter_the_interception(self) -> None:
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position()
        harness.renderer.report_absolute_cursor_row(6)
        assert harness.renderer._min_available_height > 0

    def test_an_abandoned_reservation_asks_for_nothing(self) -> None:
        """Emission has stopped; a request would put bytes into a terminal being given back."""
        harness = self.bound()
        harness.bridge.stop_reserved_emission(OSError("terminal went away"))
        harness.stream_recorder.truncate(0)
        harness.stream_recorder.seek(0)
        harness.renderer.request_absolute_cursor_position()
        assert harness.stream_recorder.getvalue() == ""

    def test_unbinding_restores_both(self) -> None:
        harness = Harness()
        request = harness.renderer.request_absolute_cursor_position
        report = harness.renderer.report_absolute_cursor_row
        harness.bridge.bind(harness.app)
        harness.bridge.unbind()
        assert harness.renderer.request_absolute_cursor_position == request
        assert harness.renderer.report_absolute_cursor_row == report


class TestCommittedFrameNotification:
    def test_a_committed_frame_notifies_once(self) -> None:
        committed: list[int] = []
        harness = Harness()
        harness.bridge.bind(harness.app)
        harness.bridge.set_frame_committed_handler(lambda: committed.append(1))
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert committed == [1]

    def test_a_frame_that_could_not_be_prepared_notifies_nobody(self) -> None:
        committed: list[int] = []
        harness = Harness(content=lambda: harness.bridge.note_managed_write() or "hello")
        harness.bridge.bind(harness.app)
        harness.bridge.set_frame_committed_handler(lambda: committed.append(1))
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert committed == []

    def test_a_frame_that_could_not_be_committed_notifies_nobody(self) -> None:
        """After-render work belongs to frames the terminal actually received.

        Retired between preparing and committing, so the frame gets as far as the commit and
        is refused there -- the case a preparation that never started cannot reach.
        """
        committed: list[int] = []
        handover = RetiringLock()
        harness = Harness(lock=TerminalLock(lock=handover))
        harness.bridge.bind(harness.app)
        harness.bridge.set_frame_committed_handler(lambda: committed.append(1))

        # Preflight and publish take the terminal first; the third acquisition is the commit.
        handover.schedule(None, None, harness.bridge.note_owner_change)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert committed == []

    def test_the_notification_runs_outside_the_transaction(self) -> None:
        seen: list[object] = []
        harness = Harness()
        harness.bridge.bind(harness.app)
        harness.bridge.set_frame_committed_handler(lambda: seen.append(current_transaction()))
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert seen == [None]

    def test_a_skipped_frame_fires_no_after_render(self) -> None:
        """Upstream fires the event after render() returns, whatever the wrapper decided."""
        fired: list[int] = []
        harness = Harness()
        harness.bridge.bind(harness.app)
        harness.app.after_render += lambda _app: fired.append(1)
        harness.bridge.forget_prompt_anchor()
        harness.bridge.require_resynchronization("a command wrote")

        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            harness.app.after_render.fire()
        assert fired == []

    def test_a_committed_frame_fires_after_render(self) -> None:
        fired: list[int] = []
        harness = Harness()
        harness.bridge.bind(harness.app)
        harness.app.after_render += lambda _app: fired.append(1)

        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            harness.app.after_render.fire()
        assert fired == [1]

    def test_an_erase_fires_after_render(self) -> None:
        """It reached the terminal, so whatever waits on a frame has had one."""
        fired: list[int] = []
        harness = Harness()
        harness.bridge.bind(harness.app)
        harness.app.after_render += lambda _app: fired.append(1)

        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
            harness.renderer.erase()
            harness.app.after_render.fire()
        assert fired == [1]

    def test_unbinding_restores_the_event(self) -> None:
        fired: list[int] = []
        harness = Harness()
        original = harness.app.after_render.fire
        harness.bridge.bind(harness.app)
        harness.bridge.unbind()
        assert harness.app.after_render.fire == original

        harness.app.after_render += lambda _app: fired.append(1)
        harness.app.after_render.fire()
        assert fired == [1]

    def test_an_event_replaced_while_bound_is_left_alone(self) -> None:
        harness = Harness()
        harness.bridge.bind(harness.app)
        replacement = lambda: None  # noqa: E731
        harness.app.after_render.fire = replacement  # type: ignore[method-assign]
        harness.bridge.unbind()
        assert harness.app.after_render.fire is replacement


class TestDelegatingWrappers:
    """Someone else's wrapper may outlive the bridge and still call into it."""

    @pytest.fixture(autouse=True)
    def _event_loop(self) -> Any:
        """Upstream builds an asyncio Future per cursor request, which needs a loop."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            yield
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    def bound(self) -> Harness:
        harness = Harness()
        harness.stream_recorder = RecordingTtyStream()
        harness.backend.stdout = harness.stream_recorder
        harness.renderer.cpr_support = CPR_Support.SUPPORTED
        harness.bridge.bind(harness.app)
        return harness

    def test_a_wrapper_delegating_to_the_bridge_still_renders_after_unbinding(self) -> None:
        """The wrapper is kept, so what it delegates to has to keep working."""
        harness = self.bound()
        calls: list[int] = []
        delegate = harness.renderer.render

        def tracing_render(*args: Any, **kwargs: Any) -> None:
            calls.append(1)
            delegate(*args, **kwargs)

        harness.renderer.render = tracing_render  # type: ignore[method-assign]
        harness.bridge.unbind()

        harness.stream_recorder.truncate(0)
        harness.stream_recorder.seek(0)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)

        assert calls == [1]
        assert "hello" in harness.stream_recorder.getvalue()

    def test_an_unbound_bridge_renders_without_taking_the_terminal(self) -> None:
        """It is not the terminal's owner any more, so it passes the call straight through."""
        harness = self.bound()
        delegate = harness.renderer.render

        def passing_render(*args: Any, **kwargs: Any) -> None:
            delegate(*args, **kwargs)

        harness.renderer.render = passing_render  # type: ignore[method-assign]
        harness.bridge.unbind()

        harness.stream_recorder.truncate(0)
        harness.stream_recorder.seek(0)
        with set_app(harness.app):
            harness.renderer.render(harness.app, harness.app.layout)
        assert all(state is None for state in harness.stream_recorder.transactions)

    def test_a_wrapper_delegating_to_the_bridge_can_still_fire_after_render(self) -> None:
        harness = self.bound()
        fired: list[int] = []
        delegate = harness.app.after_render.fire

        def tracing_fire() -> None:
            fired.append(1)
            delegate()

        harness.app.after_render.fire = tracing_fire  # type: ignore[method-assign]
        harness.bridge.unbind()

        handled: list[int] = []
        harness.app.after_render += lambda _app: handled.append(1)
        harness.app.after_render.fire()

        assert fired == [1]
        assert handled == [1]

    def test_delegated_erase_and_clear_take_no_transaction_after_unbinding(self) -> None:
        """A retired bridge is not the terminal's owner and must not act as one.

        Taking its lock is not harmless: whoever clears the screen may hold another lock, which
        a thread that has the terminal could be waiting for.
        """
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        erase, clear = harness.renderer.erase, harness.renderer.clear

        def passing_erase(*args: Any, **kwargs: Any) -> None:
            erase(*args, **kwargs)

        def passing_clear() -> None:
            clear()

        harness.renderer.erase = passing_erase  # type: ignore[method-assign]
        harness.renderer.clear = passing_clear  # type: ignore[method-assign]
        harness.bridge.unbind()
        harness.bridge.require_resynchronization("before the delegated calls")

        harness.stream_recorder.transactions.clear()
        with set_app(harness.app):
            harness.renderer.erase()
            harness.renderer.clear()

        assert harness.stream_recorder.transactions
        assert all(state is None for state in harness.stream_recorder.transactions)

    def test_a_delegated_clear_does_not_invalidate_the_retired_bridge(self) -> None:
        """Its state describes a terminal it no longer owns; changing it means nothing."""
        harness = self.bound()
        harness.renderer.request_absolute_cursor_position = lambda: None  # type: ignore[method-assign]
        harness.bridge.set_prompt_anchor(7)
        clear = harness.renderer.clear

        def passing_clear() -> None:
            clear()

        harness.renderer.clear = passing_clear  # type: ignore[method-assign]
        harness.bridge.unbind()

        with set_app(harness.app):
            harness.renderer.clear()
        assert harness.bridge.prompt_anchor == 7

    def test_delegated_cursor_reports_still_work_after_unbinding(self) -> None:
        harness = self.bound()
        request = harness.renderer.request_absolute_cursor_position
        report = harness.renderer.report_absolute_cursor_row

        def passing_request() -> None:
            request()

        def passing_report(row: int) -> None:
            report(row)

        harness.renderer.request_absolute_cursor_position = passing_request  # type: ignore[method-assign]
        harness.renderer.report_absolute_cursor_row = passing_report  # type: ignore[method-assign]
        harness.bridge.unbind()

        harness.renderer.request_absolute_cursor_position()
        harness.renderer.report_absolute_cursor_row(4)
        assert harness.renderer._min_available_height == 23 - 4 + 1
