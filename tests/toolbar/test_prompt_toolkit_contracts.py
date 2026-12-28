"""Contract tests for the prompt_toolkit internals which reserved toolbar rendering depends on.

These lock assumptions that are *not* part of prompt_toolkit's public API. They exist so a
dependency upgrade fails loudly here rather than silently breaking terminal rendering, and
so the Windows-only facts are exercised by CI, which is the only place they can run.

Each class says what depends on the facts it tests.
"""

import asyncio
import inspect
import sys
from typing import Any

import prompt_toolkit.renderer
import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.input import DummyInput
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import DummyOutput, Output
from prompt_toolkit.renderer import Renderer
from prompt_toolkit.styles import default_ui_style

from cmd2.toolbar.output_recorder import Operation, PreflightFacts, RecordingOutput

WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows backend is importable only on Windows")


def make_renderer(output: Output) -> Renderer:
    return Renderer(default_ui_style(), output)


def make_app() -> "Application[Any]":
    """Build a minimal application to render."""
    return Application(
        layout=Layout(Window(FormattedTextControl("hello"))),
        output=DummyOutput(),
        input=DummyInput(),
    )


class TestCursorPositionArithmetic:
    """Protects the geometry model: physical CPR rows against a virtual total."""

    def test_available_height_is_rows_minus_row_plus_one(self) -> None:
        """The reserved-row geometry model depends on this exact formula."""
        output = DummyOutput()
        renderer = make_renderer(output)
        renderer.report_absolute_cursor_row(5)
        assert renderer._min_available_height == output.get_size().rows - 5 + 1

    def test_cursor_in_the_reserved_band_yields_nonpositive_height(self) -> None:
        """A cursor report answered from the reserved row gives no usable height.

        With the region anchored at row 1, a virtual height of U and a physical cursor on
        row H > U gives a nonpositive result. On a VT backend -- where there is no native
        rows-below query to fall back on -- that leaves height_is_known false, so the
        toolbar is not drawn at all, with no error.
        """
        physical_rows, reserved = 24, 1
        usable = physical_rows - reserved

        class Vt100LikeOutput(DummyOutput):
            """A virtual size, and no native rows-below query -- as on POSIX."""

            def get_size(self):  # type: ignore[no-untyped-def]
                size = super().get_size()
                return type(size)(rows=usable, columns=size.columns)

            def get_rows_below_cursor_position(self) -> int:
                raise NotImplementedError

        renderer = make_renderer(Vt100LikeOutput())
        renderer.report_absolute_cursor_row(physical_rows)  # cursor parked in the band
        assert renderer._min_available_height <= 0
        assert not renderer.height_is_known

    def test_a_cursor_inside_the_usable_region_keeps_height_known(self) -> None:
        """The counterpart of the test above: the same setup, with the cursor in the usable area."""
        physical_rows, reserved = 24, 1
        usable = physical_rows - reserved

        class Vt100LikeOutput(DummyOutput):
            def get_size(self):  # type: ignore[no-untyped-def]
                size = super().get_size()
                return type(size)(rows=usable, columns=size.columns)

            def get_rows_below_cursor_position(self) -> int:
                raise NotImplementedError

        renderer = make_renderer(Vt100LikeOutput())
        renderer.report_absolute_cursor_row(usable)  # last usable row
        assert renderer._min_available_height == 1
        assert renderer.height_is_known

    def test_the_reply_is_in_the_key_buffer_while_its_row_is_reported(self) -> None:
        """Upstream passes on only the row. The bridge reads the column from the reply itself."""
        app = make_app()
        seen = []

        def report(row: int) -> None:
            seen.append((row, app.key_processor.key_buffer[-1]))

        async def reply() -> None:
            app.key_processor.feed(KeyPress(Keys.CPRResponse, "\x1b[5;7R"))
            app.key_processor.process_keys()

        app.renderer.report_absolute_cursor_row = report  # type: ignore[method-assign]
        with set_app(app):
            asyncio.run(reply())
        ((row, key),) = seen
        assert row == 5
        assert (key.key, key.data) == (Keys.CPRResponse, "\x1b[5;7R")


class TestEraseInterceptionPoints:
    """Protects the toolbar from erases: both of the renderer's go through Output, where they can be bounded."""

    def test_output_interface_exposes_both_erase_operations(self) -> None:
        assert callable(getattr(Output, "erase_down", None))
        assert callable(getattr(Output, "erase_screen", None))

    def test_renderer_erase_goes_through_output_erase_down(self) -> None:
        """`renderer.erase()` must remain interceptable at the Output boundary."""
        calls: list[str] = []

        class RecordingOutput(DummyOutput):
            def erase_down(self) -> None:
                calls.append("erase_down")

        make_renderer(RecordingOutput()).erase()
        assert "erase_down" in calls

    def test_renderer_clear_goes_through_output_erase_screen(self) -> None:
        """Ctrl-L must remain interceptable; an unbounded ED2 would wipe the reserved row."""
        calls: list[str] = []

        class RecordingOutput(DummyOutput):
            def erase_screen(self) -> None:
                calls.append("erase_screen")

        make_renderer(RecordingOutput()).clear()
        assert "erase_screen" in calls


class TestDiffBaseline:
    """After a frame is discarded the next one is drawn in full, which takes a renderer with no last screen."""

    def test_renderer_starts_with_no_diff_baseline(self) -> None:
        assert make_renderer(DummyOutput())._last_screen is None

    def test_reset_clears_the_diff_baseline(self) -> None:
        renderer = make_renderer(DummyOutput())
        renderer._last_screen = object()  # type: ignore[assignment]
        renderer.reset()
        assert renderer._last_screen is None


@WINDOWS_ONLY
class TestWindowsBackendContract:
    """Windows facts which reserved rendering relies on. CI is the only place these can run."""

    def test_windows10_output_is_a_registered_virtual_subclass(self) -> None:
        """isinstance succeeds, but it is not in the MRO -- capability checks must not
        rely on inheritance."""
        from prompt_toolkit.output.windows10 import Windows10_Output

        assert issubclass(Windows10_Output, Output)
        assert Output not in Windows10_Output.__mro__

    def test_geometry_is_delegated_natively(self) -> None:
        """Adapting get_size() alone is insufficient; available height comes from Win32."""
        from prompt_toolkit.output.windows10 import Windows10_Output

        source = inspect.getsource(Windows10_Output.__getattr__)
        assert "get_size" in source
        assert "get_rows_below_cursor_position" in source

    def test_inner_vt100_output_has_a_zero_size_stub(self) -> None:
        """Anything wrapping Windows10_Output must never consult vt100_output.get_size()."""
        from prompt_toolkit.output.windows10 import Windows10_Output

        assert "Size(0, 0)" in inspect.getsource(Windows10_Output.__init__)

    def test_the_console_api_is_beside_the_escape_sequences(self) -> None:
        """Moving the cursor with it has a classic console show the part of its buffer it draws in."""
        from prompt_toolkit.output.win32 import Win32Output
        from prompt_toolkit.output.windows10 import Windows10_Output

        assert "self.win32_output = Win32Output(" in inspect.getsource(Windows10_Output.__init__)
        assert "SetConsoleCursorPosition" in inspect.getsource(Win32Output.cursor_goto)

    def test_legacy_win32_erase_down_is_a_separate_implementation(self) -> None:
        """The VT sequence replacement does not reach legacy Win32Output."""
        from prompt_toolkit.output.vt100 import Vt100_Output
        from prompt_toolkit.output.win32 import Win32Output

        assert Win32Output.erase_down is not Vt100_Output.erase_down


class TestDiscardedFrameRecoveryContract:
    """Why recovering from a discarded frame takes what it does, in case a new prompt-toolkit changes that.

    Each test proves one of the reasons recovery is what it is: why clearing the diff baseline
    is not sufficient, and why upstream's own ``reset()`` is not an acceptable substitute for
    the narrow initialization the bridge performs.
    """

    def test_render_latches_mode_flags_beside_their_emission(self) -> None:
        """A discarded frame leaves the flag ahead of the terminal, and nothing re-tests it."""
        facts = PreflightFacts.capture(DummyOutput())
        renderer = make_renderer(DummyOutput())
        app = make_app()
        first = RecordingOutput(facts)
        renderer.output = first
        with set_app(app):
            renderer.render(app, app.layout)
        assert Operation("enable_bracketed_paste") in first.operations
        assert renderer._bracketed_paste_enabled is True

        # Discard that frame's output. A second render emits nothing to re-enable it.
        second = RecordingOutput(facts)
        renderer.output = second
        renderer._last_screen = None
        with set_app(app):
            renderer.render(app, app.layout)
        assert Operation("enable_bracketed_paste") not in second.operations

    def test_the_upstream_reset_emits_operations(self) -> None:
        """Which is why recovery cannot simply call it: it writes to a terminal we are mid-fix."""
        renderer = make_renderer(DummyOutput())
        recorder = RecordingOutput(PreflightFacts.capture(DummyOutput()))
        renderer.output = recorder
        renderer.reset()
        assert recorder.operations != ()

    def test_the_upstream_reset_rewrites_available_height_bookkeeping(self) -> None:
        renderer = make_renderer(DummyOutput())
        renderer.report_absolute_cursor_row(5)
        assert renderer._min_available_height > 0
        renderer.reset()
        assert renderer._min_available_height == 0

    def test_a_full_repaint_still_moves_from_the_believed_cursor_position(self) -> None:
        """So an uncommitted cursor position sends the repaint to the wrong origin."""
        source = inspect.getsource(prompt_toolkit.renderer._output_screen_diff)
        assert "current_pos" in source
        assert '"\\r\\n" * (new.y - current_y)' in source or "\\r\\n" in source
        assert "_cursor_pos" in inspect.getsource(Renderer.render)
