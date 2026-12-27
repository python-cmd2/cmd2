"""Tests for owning the reservation across one command loop.

Binding is the part that has to be exactly right. The renderer keeps its own reference to the
output it was built with, so changing only ``Application.output`` leaves the renderer drawing
through the unwrapped backend -- over the reserved row. Restoration has to be just as exact:
a backend left wrapped after the loop ends would report a short terminal to whatever runs next.
"""

import signal
import threading
from typing import Any

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.filters import Condition
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.output import ColorDepth, DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.shortcuts import PromptSession
from prompt_toolkit.styles import Style

from cmd2.toolbar.reserved_output import ReservedOutput
from cmd2.toolbar.reserved_toolbar import ReservedToolbar, native_toolbar_container
from cmd2.toolbar.terminal_transaction import TerminalTransactionViolationError
from cmd2.toolbar.toolbar_painter import ToolbarPainter

from .support import LAST_BLANK, TtyStringIO


class Harness:
    """A prompt session over a terminal whose size the test controls."""

    def __init__(self, rows: int = 24, columns: int = 80, toolbar: Any = "STATUS") -> None:
        self.stream = TtyStringIO()
        self.size = Size(rows=rows, columns=columns)
        self.backend = Vt100_Output(self.stream, lambda: self.size)
        self._pipe = create_pipe_input()
        self.pipe = self._pipe.__enter__()
        self.session: PromptSession[str] = PromptSession(input=self.pipe, output=self.backend, bottom_toolbar="STATUS")
        self.toolbar = ReservedToolbar(self.session, lambda: self.session.bottom_toolbar)
        self.messages: list[str] = []
        self.toolbar.message_handler = self.messages.append
        self.clear()

    def close(self) -> None:
        """Release the pipe input."""
        self._pipe.__exit__(None, None, None)

    def clear(self) -> None:
        """Discard everything written so far."""
        self.stream.truncate(0)
        self.stream.seek(0)

    def written(self) -> str:
        """Everything written since the last clear."""
        return self.stream.getvalue()

    @property
    def app(self) -> Any:
        """The session's application."""
        return self.session.app


@pytest.mark.parametrize("guest_fails", [False, True])
def test_failed_reacquisition_releases_bindings_without_masking_the_guest(monkeypatch, guest_fails) -> None:
    harness = Harness()
    try:
        with harness.toolbar:
            display = harness.toolbar.display

            def fail():
                raise OSError("resume failed")

            monkeypatch.setattr(display, "reacquire_region_after_handoff", fail)
            expected = ValueError if guest_fails else OSError

            def run_guest():
                with harness.toolbar.suspended():
                    if guest_fails:
                        raise ValueError("guest failed")

            with pytest.raises(expected, match="guest failed" if guest_fails else "resume failed"):
                run_guest()
            assert harness.toolbar.bridge is None
            assert harness.app.output is harness.backend
            assert display.lease_depth == 0
            assert [("resume failed" in message) for message in harness.messages] == ([True] if guest_fails else [])
    finally:
        harness.close()


class TestBinding:
    def test_starting_binds_the_application_and_its_renderer(self) -> None:
        harness = Harness()
        try:
            assert harness.toolbar.start() is True
            adapter = harness.toolbar.display.output
            assert isinstance(adapter, ReservedOutput)
            assert harness.app.output is adapter
            assert harness.app.renderer.output is adapter
        finally:
            harness.close()

    def test_the_renderer_is_bound_as_well_as_the_application(self) -> None:
        """The renderer holds its own reference; binding only the application misses it."""
        harness = Harness()
        try:
            harness.toolbar.start()
            assert harness.app.renderer.output is harness.app.output
        finally:
            harness.close()

    def test_the_application_sees_the_usable_height(self) -> None:
        harness = Harness(rows=24)
        try:
            harness.toolbar.start()
            assert harness.app.output.get_size() == Size(rows=23, columns=80)
        finally:
            harness.close()

    def test_the_region_is_installed_before_anything_renders(self) -> None:
        harness = Harness(rows=24)
        try:
            harness.toolbar.start()
            assert "\x1b[1;23r" in harness.written()
        finally:
            harness.close()

    def test_stopping_restores_the_original_objects(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            harness.toolbar.stop()
            assert harness.app.output is harness.backend
            assert harness.app.renderer.output is harness.backend
        finally:
            harness.close()

    def test_stopping_releases_the_region(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            harness.clear()
            harness.toolbar.stop()
            assert "\x1b[r" in harness.written()
        finally:
            harness.close()

    def test_stopping_writes_to_the_terminal_with_its_lock_held(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Output of another thread would go between two of the sequences which give the rows back."""
        harness = Harness()
        harness.toolbar.start()
        flush = harness.backend.flush
        held = []

        def recorded_flush() -> None:
            held.append(harness.toolbar.lock.active)
            flush()

        monkeypatch.setattr(harness.backend, "flush", recorded_flush)
        harness.toolbar.stop()
        assert held
        assert all(held)

    def test_stopping_twice_does_nothing_the_second_time(self) -> None:
        """Teardown runs from more than one place; it has to be safe to repeat."""
        harness = Harness()
        try:
            harness.toolbar.start()
            harness.toolbar.stop()
            harness.clear()
            harness.toolbar.stop()
            assert harness.written() == ""
        finally:
            harness.close()

    def test_an_unqualified_backend_binds_nothing(self) -> None:
        """Capability is exact class identity, so a subclass is not qualified. Below the floor
        a lease and a bridge are kept for the resize that may make a reservation possible;
        an unqualified backend can never reserve, so nothing is bound at all."""

        class OtherOutput(Vt100_Output):
            pass

        stream = TtyStringIO()
        backend = OtherOutput(stream, lambda: Size(rows=24, columns=80))
        with create_pipe_input() as pipe:
            session: PromptSession[str] = PromptSession(input=pipe, output=backend, bottom_toolbar="STATUS")
            toolbar = ReservedToolbar(session, lambda: session.bottom_toolbar)
            # The session's own renderer writes cursor-shape sequences on creation; what
            # matters is that starting and stopping the toolbar adds nothing to them.
            before = stream.getvalue()
            assert toolbar.start() is False
            assert session.app.output is backend
            assert session.app.renderer.output is backend
            assert toolbar.bridge is None
            assert toolbar.is_active is False
            toolbar.stop()
            assert stream.getvalue() == before

    def test_a_terminal_too_short_to_reserve_keeps_a_resize_bridge(self) -> None:
        """Below the floor the full-size adapter retains a retry path and cleans up normally."""
        harness = Harness(rows=2)
        try:
            assert harness.toolbar.start() is False
            assert isinstance(harness.app.output, ReservedOutput)
            assert harness.app.renderer.output is harness.app.output
            assert harness.app.output.get_size() == Size(rows=2, columns=80)
            assert harness.toolbar.bridge is not None
            assert harness.toolbar.display.lease_depth == 1
            assert harness.toolbar.start() is False
            assert harness.toolbar.display.lease_depth == 1
            assert harness.toolbar.is_active is False
            harness.toolbar.stop()
            assert harness.app.output is harness.backend
            assert harness.app.renderer.output is harness.backend
        finally:
            harness.close()

    def test_the_context_manager_restores_when_the_body_raises(self) -> None:
        harness = Harness()
        try:
            with pytest.raises(ZeroDivisionError), harness.toolbar:
                raise ZeroDivisionError
            assert harness.app.output is harness.backend
            assert harness.toolbar.is_active is False
        finally:
            harness.close()


class TestComponents:
    def test_the_bridge_and_painter_exist_while_active(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            assert harness.toolbar.bridge is not None
            assert harness.toolbar.painter is not None
            assert harness.toolbar.is_active is True
        finally:
            harness.close()

    def test_they_are_gone_once_stopped(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            harness.toolbar.stop()
            assert harness.toolbar.bridge is None
            assert harness.toolbar.painter is None
        finally:
            harness.close()

    def test_the_bridge_is_bound_to_the_application_renderer(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            assert harness.toolbar.bridge is not None
            assert harness.toolbar.bridge._renderer is harness.app.renderer
        finally:
            harness.close()

    def test_the_painter_reads_the_content_provider_dynamically(self) -> None:
        """Assigning a new ``bottom_toolbar`` must reach the band without a restart."""
        harness = Harness()
        try:
            harness.toolbar.start()
            harness.session.bottom_toolbar = "CHANGED"
            painter = harness.toolbar.painter
            assert painter is not None
            prepared = painter.prepare(harness.toolbar.content)
            assert prepared is not None
            assert "CHANGED" in "".join(cell.char for cell in prepared.frame.rows[0])
        finally:
            harness.close()

    def test_one_lock_is_shared_by_the_bridge_and_the_painter(self) -> None:
        """Two locks would serialize each writer against itself and neither against the other."""
        harness = Harness()
        try:
            harness.toolbar.start()
            assert harness.toolbar.painter._lock is harness.toolbar.bridge._lock
        finally:
            harness.close()

    def test_asking_for_the_display_before_starting_says_so(self) -> None:
        harness = Harness()
        try:
            with pytest.raises(RuntimeError, match="not started"):
                _ = harness.toolbar.display
        finally:
            harness.close()

    def test_the_shared_lock_is_reachable(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            assert harness.toolbar.lock is harness.toolbar.painter._lock
        finally:
            harness.close()

    def test_starting_twice_keeps_the_first_reservation(self) -> None:
        """A second start must not stack a lease the single stop would not release."""
        harness = Harness()
        try:
            harness.toolbar.start()
            display = harness.toolbar.display
            assert harness.toolbar.start() is True
            assert harness.toolbar.display is display
            harness.toolbar.stop()
            assert harness.app.output is harness.backend
        finally:
            harness.close()


class TestNativeToolbarSuppression:
    def test_the_native_toolbar_window_is_hidden_while_reserved(self) -> None:
        """Two toolbars would be drawn otherwise: the native one and the painted band."""
        harness = Harness()
        try:
            container = native_toolbar_container(harness.session)
            assert container is not None
            assert container.filter() is True
            harness.toolbar.start()
            assert container.filter() is False
        finally:
            harness.close()

    def test_the_original_filter_is_restored(self) -> None:
        harness = Harness()
        try:
            container = native_toolbar_container(harness.session)
            assert container is not None
            original = container.filter
            harness.toolbar.start()
            harness.toolbar.stop()
            assert container.filter is original
            assert container.filter() is True
        finally:
            harness.close()

    def test_the_window_reappears_even_if_the_filter_is_never_restored(self) -> None:
        """The suppression asks whether the toolbar is active rather than latching a False."""
        harness = Harness()
        try:
            container = native_toolbar_container(harness.session)
            assert container is not None
            harness.toolbar.start()
            suppressed = container.filter
            harness.toolbar.stop()
            assert suppressed() is True
        finally:
            harness.close()

    def test_the_content_provider_is_left_alone(self) -> None:
        """Callers read this attribute to mean 'a toolbar is configured'."""
        harness = Harness()
        try:
            harness.toolbar.start()
            assert harness.session.bottom_toolbar == "STATUS"
        finally:
            harness.close()

    def test_an_unrecognized_layout_is_refused_explicitly(self) -> None:
        harness = Harness()
        try:
            harness.session.app.layout = Layout(Window())
            with pytest.raises(RuntimeError, match="bottom toolbar"):
                harness.toolbar.start()
        finally:
            harness.close()

    def test_an_unrecognized_layout_has_no_container_to_find(self) -> None:
        harness = Harness()
        try:
            harness.session.app.layout = Layout(Window())
            assert native_toolbar_container(harness.session) is None
        finally:
            harness.close()

    def test_a_layout_whose_last_child_is_not_the_toolbar_has_no_container(self) -> None:
        """The shape check is about the toolbar window, not merely about the root's type."""
        harness = Harness()
        try:
            harness.session.app.layout = Layout(HSplit([Window(), Window()]))
            assert native_toolbar_container(harness.session) is None
        finally:
            harness.close()


class TestFirstPaint:
    def test_the_band_is_painted_when_the_reservation_starts(self) -> None:
        """The toolbar has to be there from the first prompt, not from the first refresh."""
        harness = Harness()
        try:
            harness.toolbar.start()
            assert "\x1b[9999;1H" in harness.written()
            assert "STATUS" in harness.written()
        finally:
            harness.close()

    def test_the_band_is_drawn_as_a_bar_as_the_native_toolbar_is(self) -> None:
        """prompt-toolkit draws its toolbar in reverse video, by its default style for an application.

        Text and the padding after it are both part of the bar.
        """
        harness = Harness()
        try:
            harness.toolbar.start()
            reverse = "\x1b[0;7m"
            assert f"{reverse}STATUS{reverse}{' ' * 73}{LAST_BLANK}" in harness.written()
        finally:
            harness.close()

    def test_the_band_follows_the_application_s_style_transformation(self) -> None:
        """One which swaps light and dark colors changes the prompt, so the toolbar has to go with it."""
        harness = Harness()
        try:
            harness.session.bottom_toolbar = [("noreverse fg:#202020 bg:#ffff80", "STATUS")]
            harness.session.color_depth = ColorDepth.DEPTH_24_BIT
            harness.toolbar.start()
            assert "38;2;32;32;32;48;2;255;255;128mSTATUS" in harness.written()
            harness.clear()
            harness.session.swap_light_and_dark_colors = True
            harness.toolbar.refresh()
            swapped = harness.app.style_transformation.transform_attrs(
                harness.app.renderer.style.get_attrs_for_style_str("noreverse fg:#202020 bg:#ffff80")
            )
            red, green, blue = (int(swapped.bgcolor[at : at + 2], 16) for at in (0, 2, 4))
            assert (red, green, blue) != (255, 255, 128)
            assert f"48;2;{red};{green};{blue}mSTATUS" in harness.written()
        finally:
            harness.close()

    def test_the_band_is_styled_as_the_application_styles_its_own_toolbar(self) -> None:
        """A theme's rule for the toolbar, or for its text, reaches the band as it does the window."""
        harness = Harness()
        try:
            harness.toolbar.start()
            painter = harness.toolbar.painter
            assert painter is not None
            assert painter.last_frame is not None
            styles = {cell.style for cell in painter.last_frame.rows[0]}
            native = harness.app._merged_style
            text = native.get_attrs_for_style_str("class:bottom-toolbar class:bottom-toolbar.text")
            padding = native.get_attrs_for_style_str("class:bottom-toolbar")
            assert {painter._style.get_attrs_for_style_str(style) for style in styles} == {text, padding}
            assert text.reverse
            assert padding.reverse
            assert {tuple(style.split()) for style in styles} == {
                ("class:bottom-toolbar", "class:bottom-toolbar.text"),
                ("class:bottom-toolbar",),
            }
        finally:
            harness.close()

    def test_a_style_of_the_session_is_used(self) -> None:
        """An application can give its session a style of its own, which prompt-toolkit reads each time it draws."""
        harness = Harness()
        harness.session.style = Style.from_dict({"bottom-toolbar": "noreverse bg:#112233", "bottom-toolbar.text": "bold"})
        try:
            harness.toolbar.start()
            painter = harness.toolbar.painter
            prepared = painter.prepare(lambda: "STATUS")
            text, padding = (prepared.attrs[prepared.frame.rows[0][column].style] for column in (0, 79))
            assert (text.bgcolor, text.reverse, text.bold) == ("112233", False, True)
            assert (padding.bgcolor, padding.reverse) == ("112233", False)

            harness.session.style = Style.from_dict({"bottom-toolbar": "bg:#445566"})
            prepared = painter.prepare(lambda: "STATUS")
            assert prepared.attrs[prepared.frame.rows[0][0].style].bgcolor == "445566"
        finally:
            harness.close()

    def test_refreshing_repaints_changed_content(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            harness.session.bottom_toolbar = "CHANGED"
            harness.clear()
            assert harness.toolbar.refresh() is True
            # Only the cells that differ from "STATUS" are rewritten -- the shared "A" is
            # left alone -- so the band is checked through the frame the painter published
            # rather than by looking for the whole string in the stream.
            painter = harness.toolbar.painter
            assert painter is not None
            assert painter.last_frame is not None
            assert "".join(cell.char for cell in painter.last_frame.rows[0]).startswith("CHANGED")
            assert "\x1b[9999;" in harness.written()
        finally:
            harness.close()

    def test_refreshing_unchanged_content_writes_nothing(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            harness.clear()
            assert harness.toolbar.refresh() is False
            assert harness.written() == ""
        finally:
            harness.close()

    def test_a_failing_content_callback_paints_nothing(self) -> None:
        """The painter keeps the last good frame; the refresh simply reports it wrote nothing."""

        def boom() -> str:
            raise RuntimeError("callback failed")

        harness = Harness()
        try:
            harness.toolbar.start()
            harness.toolbar.content = boom
            harness.clear()
            assert harness.toolbar.refresh() is False
            assert harness.written() == ""
        finally:
            harness.close()

    def test_refreshing_while_stopped_does_nothing(self) -> None:
        harness = Harness()
        try:
            assert harness.toolbar.refresh() is False
        finally:
            harness.close()


class TestStartupFailure:
    def test_a_failed_first_paint_leaves_no_reservation_behind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``__enter__`` raising means ``__exit__`` never runs, so start must undo what it did."""

        def boom(self: Any, prepared: Any) -> bool:
            raise OSError("terminal went away")

        harness = Harness()
        try:
            monkeypatch.setattr(ToolbarPainter, "paint", boom)
            harness.clear()
            with pytest.raises(OSError, match="terminal went away"):
                harness.toolbar.start()

            assert harness.toolbar.is_active is False
            assert harness.app.output is harness.backend
            assert harness.app.renderer.output is harness.backend
            assert "\x1b[r" in harness.written()
        finally:
            harness.close()

    def test_a_failed_start_restores_the_native_toolbar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(self: Any, prepared: Any) -> bool:
            raise OSError("terminal went away")

        harness = Harness()
        try:
            container = native_toolbar_container(harness.session)
            assert container is not None
            original = container.filter
            monkeypatch.setattr(ToolbarPainter, "paint", boom)
            with pytest.raises(OSError, match="terminal went away"):
                harness.toolbar.start()
            assert container.filter is original
        finally:
            harness.close()

    def test_a_failed_start_can_be_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rollback has to leave the object usable, not merely leave the terminal clean."""
        failures = {"count": 1}
        real_paint = ToolbarPainter.paint

        def sometimes(self: Any, prepared: Any) -> bool:
            if failures["count"]:
                failures["count"] -= 1
                raise OSError("terminal went away")
            return bool(real_paint(self, prepared))

        harness = Harness()
        try:
            monkeypatch.setattr(ToolbarPainter, "paint", sometimes)
            with pytest.raises(OSError, match="terminal went away"):
                harness.toolbar.start()
            assert harness.toolbar.is_active is False
            assert harness.toolbar.start() is True
            assert harness.toolbar.is_active is True
        finally:
            harness.close()


class TestRestorationOwnership:
    def test_the_renderer_gets_its_own_original_output_back(self) -> None:
        """The renderer's output need not be the application's."""
        harness = Harness()
        try:
            other = Vt100_Output(TtyStringIO(), lambda: Size(rows=24, columns=80))
            harness.app.renderer.output = other

            harness.toolbar.start()
            harness.toolbar.stop()

            assert harness.app.output is harness.backend
            assert harness.app.renderer.output is other
        finally:
            harness.close()

    def test_a_filter_installed_while_reserved_survives_teardown(self) -> None:
        """Putting the original back regardless would discard whatever has replaced ours."""
        harness = Harness()
        try:
            container = native_toolbar_container(harness.session)
            assert container is not None
            harness.toolbar.start()

            replacement = Condition(lambda: True)
            container.filter = replacement
            harness.toolbar.stop()

            assert container.filter is replacement
        finally:
            harness.close()

    def test_the_filter_is_restored_when_it_is_still_ours(self) -> None:
        harness = Harness()
        try:
            container = native_toolbar_container(harness.session)
            assert container is not None
            original = container.filter
            harness.toolbar.start()
            harness.toolbar.stop()
            assert container.filter is original
        finally:
            harness.close()


class PartialWriteStream(TtyStringIO):
    """Writes a prefix of chosen flushed batches and then fails, as a real terminal can."""

    def __init__(self, *, keep: int = 12) -> None:
        super().__init__()
        self._armed: str | None = None
        self._keep = keep

    def fail_next(self, containing: str = "") -> None:
        """Fail the next flushed batch, or the next one with the given text in it, whenever it comes.

        Counting batches is brittle -- cleanup after a failure emits one of its own -- so
        tests that care about *which* paint fails arm it directly instead.
        """
        self._armed = containing

    def write(self, text: str) -> int:
        if self._armed is not None and self._armed in text:
            self._armed = None
            super().write(text[: self._keep])
            raise OSError("terminal went away")
        return super().write(text)


class TestPartialStartupPaint:
    def test_a_half_written_first_paint_leaves_no_state_behind(self) -> None:
        """The cursor can still be in the band then, and has to leave it before the region is released."""
        harness = Harness()
        try:
            harness.stream = PartialWriteStream()
            harness.backend.stdout = harness.stream

            def first_paint():
                # Arm after acquisition, when the painter evaluates its content. Counting
                # startup flushes would fail the wrong operation when acquisition changes.
                harness.stream.fail_next(containing="\x1b[?7l")
                return "TOOLBAR"

            harness.session.bottom_toolbar = first_paint
            with pytest.raises(OSError, match="terminal went away"):
                harness.toolbar.start()

            written = harness.stream.getvalue()
            # Wrap mode and cursor are put back before the margins are released, so the
            # release does not save a cursor that is still inside the band.
            assert written.index("\x1b[?7l") < written.index("\x1b[?7h") < written.rindex("\x1b[r")
            assert harness.toolbar.is_active is False
            assert harness.app.output is harness.backend
        finally:
            harness.close()


class TestRefreshFailure:
    def make(self) -> Harness:
        """Build a toolbar over a terminal whose next write can be failed explicitly."""
        harness = Harness()
        harness.stream = PartialWriteStream()
        harness.backend.stdout = harness.stream
        return harness

    def test_a_failed_paint_does_not_take_the_command_down(self) -> None:
        """The toolbar is cosmetic; the command that was running is not its to interrupt."""
        harness = self.make()
        try:
            harness.toolbar.start()
            harness.stream.fail_next()
            harness.session.bottom_toolbar = "CHANGED"
            assert harness.toolbar.refresh() is False
        finally:
            harness.close()

    def test_a_failed_paint_makes_the_bridge_resynchronize(self) -> None:
        """Buffering the cursor save does not prove the terminal received it."""
        harness = self.make()
        try:
            harness.toolbar.start()
            harness.stream.fail_next()
            bridge = harness.toolbar.bridge
            assert bridge is not None
            harness.session.bottom_toolbar = "CHANGED"
            harness.toolbar.refresh()
            assert bridge.needs_resynchronization is True
            assert "cursor" in (bridge.resynchronization_reason or "")
        finally:
            harness.close()

    def test_a_terminal_that_keeps_failing_gives_the_rows_back(self) -> None:
        """A terminal that fails twice is not coming back; legacy rendering is the fallback."""
        harness = Harness()
        try:
            harness.toolbar.start()
            container = native_toolbar_container(harness.session)
            assert container is not None

            harness.stream = AlwaysFailingStream()
            harness.backend.stdout = harness.stream
            harness.session.bottom_toolbar = "ONE"
            harness.toolbar.refresh()
            assert harness.toolbar.is_active is True

            harness.session.bottom_toolbar = "TWO"
            harness.toolbar.refresh()
            assert harness.toolbar.is_active is False
            # The native toolbar renders again, which is what "fall back" means here.
            assert container.filter() is True
            assert harness.messages == ["Bottom toolbar lost its reserved rows after an error: OSError('terminal went away')"]
        finally:
            harness.close()

    def test_a_successful_paint_forgets_earlier_failures(self) -> None:
        """Only *consecutive* failures mean the terminal is gone: fail, recover, fail again."""
        harness = self.make()
        try:
            harness.toolbar.start()
            harness.session.bottom_toolbar = "ONE"
            harness.stream.fail_next()
            assert harness.toolbar.refresh() is False

            harness.session.bottom_toolbar = "TWO"
            assert harness.toolbar.refresh() is True

            harness.session.bottom_toolbar = "THREE"
            harness.stream.fail_next()
            assert harness.toolbar.refresh() is False
            # The success in between reset the count, so this is failure one again.
            assert harness.toolbar.is_active is True
            assert harness.messages == []
        finally:
            harness.close()

    def test_a_failing_content_callback_is_reported_once(self) -> None:
        """The painter keeps the last frame and the rows, and the callback is tried again each time."""
        calls: list[int] = []

        def boom() -> str:
            calls.append(1)
            raise RuntimeError("callback failed")

        harness = Harness()
        try:
            harness.toolbar.start()
            harness.toolbar.content = boom
            for _ in range(3):
                assert harness.toolbar.refresh() is False
            assert len(calls) == 3
            assert harness.toolbar.is_active is True
            assert harness.messages == ["Bottom toolbar was not updated after an error: RuntimeError('callback failed')"]
        finally:
            harness.close()


class AlwaysFailingStream(TtyStringIO):
    """A terminal that has gone away."""

    def write(self, text: str) -> int:
        raise OSError("terminal went away")


class TestRenderBinding:
    def test_starting_routes_the_application_renders_through_the_bridge(self) -> None:
        harness = Harness()
        try:
            original = harness.app.renderer.render
            harness.toolbar.start()
            assert harness.app.renderer.render is not original
        finally:
            harness.close()

    def test_stopping_gives_the_renderer_its_methods_back(self) -> None:
        harness = Harness()
        try:
            original = harness.app.renderer.render
            harness.toolbar.start()
            harness.toolbar.stop()
            assert harness.app.renderer.render == original
        finally:
            harness.close()

    def test_a_failed_start_unbinds_as_well(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(self: Any, prepared: Any) -> bool:
            raise OSError("terminal went away")

        harness = Harness()
        try:
            original = harness.app.renderer.render
            monkeypatch.setattr(ToolbarPainter, "paint", boom)
            with pytest.raises(OSError, match="terminal went away"):
                harness.toolbar.start()
            assert harness.app.renderer.render == original
        finally:
            harness.close()

    def test_the_redraw_scheduler_asks_the_application(self) -> None:
        """A frame that could not be committed has to come back, and the app owns that."""
        harness = Harness()
        try:
            harness.toolbar.start()
            bridge = harness.toolbar.bridge
            assert bridge is not None
            assert bridge._redraw_scheduler == harness.app.invalidate
        finally:
            harness.close()


class TestAbandonedEmission:
    def test_the_owner_releases_when_the_bridge_gives_up(self) -> None:
        """Rendering cannot resume until the rows are back and the bridge is unbound."""
        harness = Harness()
        try:
            original_render = harness.app.renderer.render
            harness.toolbar.start()
            bridge = harness.toolbar.bridge
            assert bridge is not None
            harness.clear()

            bridge.stop_reserved_emission(OSError("terminal went away"))

            assert harness.toolbar.is_active is False
            assert "\x1b[r" in harness.written()
            assert harness.app.renderer.render == original_render
            assert harness.app.output is harness.backend
        finally:
            harness.close()

    def test_the_failure_is_still_reported(self) -> None:
        harness = Harness()
        try:
            harness.toolbar.start()
            bridge = harness.toolbar.bridge
            assert bridge is not None
            bridge.stop_reserved_emission(OSError("terminal went away"))
            assert len(harness.messages) == 1
        finally:
            harness.close()

    def test_a_failed_cleanup_releases_the_rows(self) -> None:
        """The path that truly abandons emission has to reach the owner like any other.

        Driven at the cleanup itself: a real partial commit needs a running event loop to
        render a prompt session, and what is under test here is the wiring from "cleanup
        failed" to "the owner gave the rows back", not how the commit got there.
        """
        harness = Harness()
        try:
            original_render = harness.app.renderer.render
            harness.toolbar.start()
            bridge = harness.toolbar.bridge
            assert bridge is not None

            harness.backend.stdout = AlwaysFailingStream()
            assert bridge._attempt_cleanup() is False

            assert bridge.reserved_emission_stopped is True
            assert harness.toolbar.is_active is False
            assert harness.app.renderer.render == original_render
        finally:
            harness.close()

    def test_suspending_a_toolbar_that_never_started_does_nothing(self) -> None:
        harness = Harness()
        try:
            with harness.toolbar.suspended():
                pass
            assert harness.written() == ""
        finally:
            harness.close()


class TestOverlappingSuspensions:
    """Threads can each have the terminal lent to them, and give it back in any order."""

    def test_the_rows_come_back_when_the_last_one_ends(self) -> None:
        """The first to begin can be the first to end, and the other's program still has the terminal."""
        harness = Harness()
        try:
            harness.toolbar.start()
            first, second = harness.toolbar.suspended(), harness.toolbar.suspended()
            first.__enter__()
            second.__enter__()
            harness.clear()
            first.__exit__(None, None, None)
            assert harness.written() == ""
            assert harness.toolbar.is_active is False
            second.__exit__(None, None, None)
            assert harness.toolbar.is_active is True
            assert "STATUS" in harness.written()
        finally:
            harness.close()

    def test_rows_which_a_full_screen_application_has_are_left_to_it(self) -> None:
        """It took them itself, as it does by entering the alternate screen, and takes them back itself."""
        harness = Harness()
        try:
            harness.toolbar.start()
            with harness.toolbar.suspended():
                pass
            harness.app.output.enter_alternate_screen()
            with harness.toolbar.suspended():
                pass
            assert harness.toolbar.is_active is False
            harness.app.output.quit_alternate_screen()
            assert harness.toolbar.is_active is True
        finally:
            harness.close()

    def test_one_which_begins_as_the_rows_are_taken_back_has_them_given_up_again(self, monkeypatch) -> None:
        harness = Harness()
        begun = threading.Event()
        end = threading.Event()
        seen = []

        def lend() -> None:
            with harness.toolbar.suspended():
                seen.append(harness.toolbar.is_active)
                begun.set()
                end.wait(5)
                seen.append(harness.toolbar.is_active)

        other = threading.Thread(target=lend)
        try:
            harness.toolbar.start()
            display = harness.toolbar.display
            take_back = display.reacquire_region_after_handoff

            def begin_another_and_take_back() -> None:
                monkeypatch.undo()
                other.start()
                begun.wait(0.05)
                take_back()

            monkeypatch.setattr(display, "reacquire_region_after_handoff", begin_another_and_take_back)
            with harness.toolbar.suspended():
                pass
            assert begun.wait(5)
            end.set()
            other.join()
            assert seen == [False, False]
            assert harness.toolbar.is_active is True
        finally:
            end.set()
            harness.close()


class FailingForNowStream(TtyStringIO):
    """A terminal which takes nothing for now. prompt-toolkit waits for one which is only behind."""

    failing = True

    def write(self, text: str) -> int:
        if self.failing:
            raise BlockingIOError("try again")
        return super().write(text)


class TestReleaseWhichTheTerminalDoesNotTake:
    def give_up(self, harness: Harness) -> FailingForNowStream:
        """Have the toolbar give up its rows while the terminal takes nothing."""
        harness.toolbar.start()
        stream = harness.backend.stdout = FailingForNowStream()
        for number in range(2):
            harness.session.bottom_toolbar = f"STATUS {number}"
            harness.toolbar.refresh()
        assert harness.toolbar.bridge is None
        assert len(harness.messages) == 1
        return stream

    def test_the_legacy_toolbar_takes_over_all_the_same(self) -> None:
        harness = Harness()
        stopped = []
        try:
            harness.toolbar.stopped_handler = lambda: stopped.append(harness.toolbar.is_active)
            self.give_up(harness)
            assert stopped == [False]
        finally:
            harness.close()

    @pytest.mark.parametrize("at", ["the next prompt", "the end of the command loop"])
    def test_the_scroll_region_is_reset_later(self, at) -> None:
        """The shell would have it otherwise, long after the terminal takes output again."""
        harness = Harness()
        try:
            stream = self.give_up(harness)
            again = harness.toolbar.stop if at == "the end of the command loop" else harness.toolbar.begin_prompt
            # It takes nothing yet
            again()
            stream.failing = False
            again()
            assert stream.getvalue() == "\x1b7\x1b[24;1H\x1b[0m\x1b[J\x1b[r\x1b8"
            # Once is enough
            again()
            harness.toolbar.stop()
            assert stream.getvalue().count("\x1b[r") == 1
        finally:
            harness.close()


class TestNestedPrompts:
    def test_a_nested_session_without_a_toolbar_window_is_refused(self) -> None:
        """Lending the reservation to a layout with no toolbar window would leave two toolbars."""
        harness = Harness()
        try:
            harness.toolbar.start()
            main_bridge = harness.toolbar.bridge
            nested: PromptSession[str] = PromptSession(input=harness.pipe, output=harness.backend)
            nested.app.layout = Layout(Window())
            with pytest.raises(RuntimeError, match="nested session"), harness.toolbar.prompt_session(nested):
                pass
            assert nested.app.output is harness.backend
            assert harness.toolbar.bridge is main_bridge
        finally:
            harness.close()

    def test_a_prompt_on_the_output_the_application_was_given_can_use_the_rows(self, monkeypatch) -> None:
        """On Windows what is written goes through another object than that one."""
        harness = Harness()
        try:
            harness.toolbar.start()
            nested: PromptSession[str] = PromptSession(input=harness.pipe, output=harness.backend, bottom_toolbar="NESTED")
            monkeypatch.setattr(harness.toolbar.display.terminal, "_output", DummyOutput())
            assert harness.toolbar.can_manage(nested) is True
            nested.app.output = DummyOutput()
            assert harness.toolbar.can_manage(nested) is False
        finally:
            harness.close()

    def test_suspending_invalidates_a_nested_prompt_bridge_too(self) -> None:
        """The guest program writes over the nested prompt's screen as much as the main one's."""
        harness = Harness()
        try:
            harness.toolbar.start()
            nested: PromptSession[str] = PromptSession(input=harness.pipe, output=harness.backend, bottom_toolbar="NESTED")
            with harness.toolbar.prompt_session(nested):
                bridge = harness.toolbar.bridge
                assert bridge is not None
                assert bridge is not harness.toolbar._bridge
                bridge.set_prompt_anchor(5)
                with harness.toolbar.suspended():
                    assert bridge.prompt_anchor is None
                    assert bridge.needs_resynchronization is True
                    assert "handed to another program" in (bridge.resynchronization_reason or "")
                assert "came back from another program" in (bridge.resynchronization_reason or "")
        finally:
            harness.close()


class TestJobControl:
    def test_stopping_leaves_the_application_as_it_found_it(self) -> None:
        """Upstream's method is not put back as an instance attribute when the toolbar stops.

        The command display installs its thread-safe Ctrl-Z handler only where the application
        has none of its own, so a restored bound method would keep it out for the rest of the
        session after a fallback from reserved rendering.
        """
        harness = Harness()
        try:
            with harness.toolbar:
                assert "suspend_to_background" in vars(harness.app)
            assert "suspend_to_background" not in vars(harness.app)

            def installed() -> None:
                pass

            harness.app.suspend_to_background = installed
            with harness.toolbar:
                assert harness.app.suspend_to_background is not installed
            assert harness.app.suspend_to_background is installed
        finally:
            harness.close()

    @pytest.mark.parametrize("missing", ["support", "signal"])
    def test_suspending_to_background_does_nothing_where_it_is_unsupported(
        self, monkeypatch: pytest.MonkeyPatch, missing: str
    ) -> None:
        """Without a stop signal or a supporting platform there is no process to stop."""
        harness = Harness()
        try:
            harness.toolbar.start()
            calls: list[Any] = []
            monkeypatch.setattr("cmd2.toolbar.reserved_toolbar.run_in_terminal", calls.append)
            if missing == "support":
                monkeypatch.setattr("cmd2.toolbar.reserved_toolbar.suspend_to_background_supported", lambda: False)
            else:
                monkeypatch.delattr(signal, "SIGTSTP", raising=False)
            harness.clear()
            harness.app.suspend_to_background()
            assert calls == []
            assert harness.written() == ""
            assert harness.toolbar.is_active is True
        finally:
            harness.close()


class TestReportingWhereNoLoopRuns:
    """Where no event loop runs, the user is told at once, which is safe only outside the terminal's lock."""

    def test_the_message_is_given_at_once(self) -> None:
        harness = Harness()
        try:
            harness.toolbar._report("something happened")
            assert harness.messages == ["something happened"]
        finally:
            harness.close()

    def test_it_is_refused_inside_a_terminal_transaction(self) -> None:
        """The streams take a lock of their own, which is not to be taken inside the terminal's."""
        harness = Harness()
        try:
            with harness.toolbar.lock.transaction("test"), pytest.raises(TerminalTransactionViolationError):
                harness.toolbar._report("something happened")
            assert harness.messages == []
        finally:
            harness.close()
