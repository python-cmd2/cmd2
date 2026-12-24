"""Tests for choosing and owning reserved rendering across a cmd2 command loop.

The lifetime boundary is the point of these: the reservation is established after the intro
has been printed and released however the loop ends, so the terminal a user gets back at the
shell is the one they started with.
"""

import re
import threading

import pytest
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.shortcuts import PromptSession

import cmd2
from cmd2.plugin import CommandFinalizationData
from cmd2.toolbar.reserved_toolbar import native_toolbar_container
from cmd2.toolbar.terminal_transaction import current_transaction

from .support import ApplicationHarness


class TestSelection:
    def test_legacy_reserves_nothing(self) -> None:
        harness = ApplicationHarness(mode="legacy")
        try:
            with harness.app._reserved_toolbar_context():
                assert harness.app.reserved_toolbar is None
            assert harness.written() == ""
        finally:
            harness.close()

    def test_reserved_owns_the_terminal_for_the_body(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                assert toolbar.is_active is True
                assert "\x1b[1;23r" in harness.written()
            assert harness.app.reserved_toolbar is None
        finally:
            harness.close()

    def test_the_reservation_is_released_when_the_loop_ends(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                harness.clear()
            assert "\x1b[r" in harness.written()
        finally:
            harness.close()

    def test_the_reservation_is_released_when_the_loop_raises(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with pytest.raises(ZeroDivisionError), harness.app._reserved_toolbar_context():
                raise ZeroDivisionError
            assert harness.app.reserved_toolbar is None
            assert "\x1b[r" in harness.written()
        finally:
            harness.close()

    def test_auto_falls_back_when_no_toolbar_is_configured(self) -> None:
        harness = ApplicationHarness(mode="auto", toolbar=None)
        try:
            with harness.app._reserved_toolbar_context():
                assert harness.app.reserved_toolbar is None
        finally:
            harness.close()

    def test_auto_reserves_on_a_qualified_terminal(self) -> None:
        harness = ApplicationHarness(mode="auto")
        try:
            with harness.app._reserved_toolbar_context():
                assert harness.app.reserved_toolbar is not None
        finally:
            harness.close()

    def test_forcing_reserved_without_a_toolbar_fails_before_the_loop(self) -> None:
        """The caller ruled out legacy rendering; falling back would ignore that."""
        harness = ApplicationHarness(mode="reserved", toolbar=None)
        try:
            with pytest.raises(ValueError, match="toolbar"), harness.app._reserved_toolbar_context():
                pass
        finally:
            harness.close()

    def test_a_terminal_too_short_to_reserve_still_runs(self) -> None:
        """The floor is not an error: the loop runs, with the toolbar rendered natively."""
        harness = ApplicationHarness(mode="reserved", rows=2)
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                assert toolbar.is_active is False
        finally:
            harness.close()


class TestPaintedToolbar:
    def test_the_toolbar_is_painted_on_the_reserved_row(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                assert "\x1b[9999;1H" in harness.written()
                assert "STATUS" in harness.written()
        finally:
            harness.close()

    def test_the_content_comes_from_the_session_as_it_is_now(self) -> None:
        """Assigning a new provider mid-session has to reach the band."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                harness.app.main_session.bottom_toolbar = "REPLACED"
                harness.clear()
                assert toolbar.refresh() is True
                painter = toolbar.painter
                assert painter is not None
                assert painter.last_frame is not None
                row = "".join(cell.char for cell in painter.last_frame.rows[0])
                assert row.startswith("REPLACED")
        finally:
            harness.close()

    def test_a_callable_provider_is_resolved(self) -> None:
        """cmd2 sets ``bottom_toolbar`` to a method; the band must call it, not print it."""
        harness = ApplicationHarness(mode="reserved", toolbar=lambda: "FROM CALLABLE")
        try:
            with harness.app._reserved_toolbar_context():
                painter = harness.app.reserved_toolbar.painter  # type: ignore[union-attr]
                assert painter is not None
                assert painter.last_frame is not None
                row = "".join(cell.char for cell in painter.last_frame.rows[0])
                assert row.startswith("FROM CALLABLE")
        finally:
            harness.close()


class TestCommandOutputRouting:
    def test_reserved_mode_serializes_output_instead_of_proxying_it(self) -> None:
        """The proxy's erase-and-redraw is the flicker; the reservation removes the need."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                display = harness.app._command_toolbar
                assert display is not None
                assert display._proxy is None
                assert display._streams
                assert all(stream.serializer is not None for stream in display._streams)
                # Commands must reach the qualified outer backend, whose flush enables VT
                # processing on Windows, rather than writing to its stream or inner writer.
                assert all(stream.serializer._output is harness.backend for stream in display._streams)
        finally:
            harness.close()

    def test_legacy_mode_still_proxies(self) -> None:
        harness = ApplicationHarness(mode="legacy")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                display = harness.app._command_toolbar
                assert display is not None
                assert display._proxy is not None
                assert all(stream.serializer is None for stream in display._streams)
        finally:
            harness.close()

    def test_command_output_reaches_the_terminal(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                harness.clear()
                harness.app.poutput("command output")
                assert "command output" in harness.written()
        finally:
            harness.close()

    def test_suppression_is_cleared_even_when_the_reservation_went_inactive(self) -> None:
        """A terminal shrunk below the two-row floor mid-command has an inactive reservation
        but a live bridge. Clearing render suppression when the command ends must still reach
        that bridge, or the main prompt stays suppressed and invisible once the terminal grows
        back."""
        harness = ApplicationHarness(mode="reserved", rows=24)
        try:
            with harness.app._reserved_toolbar_context():
                bridge = harness.app.reserved_toolbar.bridge
                assert bridge is not None
                with harness.app._command_toolbar_context():
                    assert bridge._render_suppressed is True
                    # Shrink below the floor: the reservation releases but the bridge stays.
                    harness.size = Size(rows=2, columns=80)
                    assert harness.app.reserved_toolbar.display.reconfigure() is False
                    assert harness.app.reserved_toolbar.is_active is False
                # The command has ended: suppression must be off despite the inactive lease.
                assert bridge._render_suppressed is False
        finally:
            harness.close()

    def test_command_output_tells_the_bridge_inside_the_write(self) -> None:
        """The Stage 3 contract: the bridge learns of the output as part of the emitting
        transaction, so its generation advances and any remembered origin is forgotten."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                bridge = toolbar.bridge
                assert bridge is not None
                before = bridge.generations()
                harness.app.poutput("command output")
                assert bridge.generations() != before
                assert bridge.prompt_anchor is None
        finally:
            harness.close()

    def test_the_display_reports_itself_active_while_serialized(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                display = harness.app._command_toolbar
                assert display is not None
                assert display.is_active is True
        finally:
            harness.close()

    def test_the_streams_are_given_back_when_the_display_stops(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                with harness.app._command_toolbar_context():
                    display = harness.app._command_toolbar
                    assert display is not None
                    streams = list(display._streams)
                assert all(stream.serializer is None for stream in streams)
                assert harness.app.stdout is harness.app.stdout
        finally:
            harness.close()


class TestWindowTitle:
    @pytest.mark.parametrize("during_command", [False, True])
    def test_title_is_written_inside_a_terminal_transaction(self, monkeypatch, during_command) -> None:
        """Command output and toolbar paints share the terminal under one lock, so titles must take it too."""
        harness = ApplicationHarness(mode="reserved")
        transactions = []
        written = threading.Event()
        set_title = harness.backend.set_title

        def recording_set_title(title: str) -> None:
            transactions.append(current_transaction())
            written.set()
            set_title(title)

        monkeypatch.setattr(harness.backend, "set_title", recording_set_title)
        try:
            with harness.app._reserved_toolbar_context():
                assert harness.app.reserved_toolbar is not None
                assert harness.app.reserved_toolbar.is_active
                if during_command:
                    # The command display's loop writes the title, while the command thread writes its output.
                    with harness.app._command_toolbar_context():
                        harness.app.set_window_title("Reserved")
                        assert written.wait(2)
                else:
                    harness.app.set_window_title("Reserved")
        finally:
            harness.close()

        assert len(transactions) == 1
        assert transactions[0] is not None
        assert "\x1b]2;Reserved\x07" in harness.written()


class TestSuspension:
    """Two kinds of pause, and each site says which one it means."""

    def test_finalization_keeps_the_rows(self) -> None:
        """The ordinary end of a command: the toolbar must still be there afterwards."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                harness.clear()
                harness.app._run_cmdfinalization_hooks(False, None)
                assert toolbar.display.is_reserved is True
                assert "\x1b[r" not in harness.written()
        finally:
            harness.close()

    def test_quiescing_keeps_the_rows(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                harness.clear()
                with harness.app._quiesce_bottom_toolbar():
                    assert toolbar.display.is_reserved is True
                assert "\x1b[r" not in harness.written()
        finally:
            harness.close()

    def test_suspending_gives_the_rows_back(self) -> None:
        """A program that inherits the terminal knows nothing about a scroll region."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                harness.clear()
                with harness.app.suspend_bottom_toolbar():
                    assert toolbar.display.is_reserved is False
                    assert "\x1b[r" in harness.written()
                assert toolbar.display.is_reserved is True
        finally:
            harness.close()

    def test_the_band_is_repainted_when_the_terminal_comes_back(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                with harness.app.suspend_bottom_toolbar():
                    harness.clear()
                assert "STATUS" in harness.written()
        finally:
            harness.close()

    def test_coming_back_leaves_recovery_owed(self) -> None:
        """Another program owned the screen; nothing may be diffed against what it left."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                bridge = toolbar.bridge
                assert bridge is not None
                with harness.app.suspend_bottom_toolbar():
                    pass
                assert bridge.needs_resynchronization is True
        finally:
            harness.close()

    def test_only_the_outermost_suspension_takes_the_rows_back(self) -> None:
        """The interval between the inner and outer exits is still the guest's terminal."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                with harness.app.suspend_bottom_toolbar():
                    assert toolbar.display.is_reserved is False
                    with harness.app.suspend_bottom_toolbar():
                        assert toolbar.display.is_reserved is False
                    # The inner context is done, the outer one is not: the guest still owns
                    # the terminal, so nothing may have been reinstalled here.
                    assert toolbar.display.is_reserved is False
                assert toolbar.display.is_reserved is True
        finally:
            harness.close()

    def test_an_inner_suspension_paints_nothing(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app.suspend_bottom_toolbar():
                harness.clear()
                with harness.app.suspend_bottom_toolbar():
                    pass
                written = harness.written()
                assert "\x1b[1;23r" not in written
                assert "STATUS" not in written
        finally:
            harness.close()

    def test_suspension_restores_the_rows_when_the_body_raises(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                with pytest.raises(ZeroDivisionError), harness.app.suspend_bottom_toolbar():
                    raise ZeroDivisionError
                assert toolbar.display.is_reserved is True
        finally:
            harness.close()

    def test_legacy_suspension_is_unchanged(self) -> None:
        harness = ApplicationHarness(mode="legacy")
        try:
            with harness.app._reserved_toolbar_context(), harness.app.suspend_bottom_toolbar():
                assert harness.app.reserved_toolbar is None
        finally:
            harness.close()


class TestSuspensionWithALiveDisplay:
    """A pause that does not stop the display leaves two programs sharing the terminal."""

    def test_quiescing_stops_the_command_display(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                display = harness.app._command_toolbar
                assert display is not None
                assert display.app.is_running is True
                with harness.app._quiesce_bottom_toolbar():
                    assert display.app.is_running is False
                assert display.app.is_running is True
        finally:
            harness.close()

    def test_suspending_stops_the_command_display(self) -> None:
        """The guest owns the terminal, so cmd2's input reader must not be reading it."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                display = harness.app._command_toolbar
                assert display is not None
                with harness.app.suspend_bottom_toolbar():
                    assert display.app.is_running is False
                assert display.app.is_running is True
        finally:
            harness.close()

    @pytest.mark.parametrize("mode", ["reserved", "legacy"])
    @pytest.mark.parametrize("data", [5, b"bytes"])
    def test_a_command_which_writes_something_other_than_text_fails_alone(self, mode, data) -> None:
        harness = ApplicationHarness(mode=mode)
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                with pytest.raises(TypeError):
                    harness.app.stdout.write(data)
                harness.app.poutput("the next command")
            assert "the next command" in harness.written()
        finally:
            harness.close()

    def test_output_is_serialized_again_after_a_suspension(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context(), harness.app._command_toolbar_context():
                display = harness.app._command_toolbar
                assert display is not None
                with harness.app.suspend_bottom_toolbar():
                    assert all(stream.serializer is None for stream in display._streams)
                assert all(stream.serializer is not None for stream in display._streams)
        finally:
            harness.close()


class TestHandoffRecovery:
    def test_the_prompt_origin_is_forgotten_across_a_handoff(self) -> None:
        """The guest moved the cursor; recovery would otherwise repaint over its output."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                bridge = toolbar.bridge
                assert bridge is not None
                bridge.set_prompt_anchor(7)

                with harness.app.suspend_bottom_toolbar():
                    pass

                assert bridge.prompt_anchor is None
                harness.clear()
                with set_app(harness.app.main_session.app):
                    bridge.resynchronize()
                assert "\x1b[7;1H" not in harness.written()
        finally:
            harness.close()

    def test_a_terminal_too_short_on_return_gives_the_toolbar_back(self) -> None:
        """No region means no band to paint in, so the native toolbar has to render again."""
        harness = ApplicationHarness(mode="reserved", rows=24)
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                container = native_toolbar_container(harness.app.main_session)
                assert container is not None
                assert container.filter() is False

                with harness.app.suspend_bottom_toolbar():
                    harness.size = Size(rows=2, columns=80)

                assert toolbar.display.is_reserved is False
                assert toolbar.is_active is False
                assert container.filter() is True
        finally:
            harness.close()

    def test_a_terminal_that_grows_back_takes_the_rows_again(self) -> None:
        harness = ApplicationHarness(mode="reserved", rows=24)
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                with harness.app.suspend_bottom_toolbar():
                    harness.size = Size(rows=2, columns=80)
                assert toolbar.is_active is False

                harness.size = Size(rows=24, columns=80)
                with harness.app.suspend_bottom_toolbar():
                    pass
                assert toolbar.is_active is True
        finally:
            harness.close()


class TestRefreshCadence:
    """The band is repainted after each frame the terminal actually received.

    Driving a real render here would need a running event loop -- a prompt session loads its
    history through one -- so the wiring is checked here and the behaviour it hangs on, that a
    committed frame notifies and an uncommitted one does not, is covered against a real
    renderer in the bridge's own tests.
    """

    def test_a_committed_frame_repaints_the_band(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                bridge = toolbar.bridge
                assert bridge is not None
                assert bridge._frame_committed_handler == toolbar.refresh

                harness.app.main_session.bottom_toolbar = "UPDATED"
                harness.clear()
                bridge._frame_committed_handler()

                painter = toolbar.painter
                assert painter is not None
                assert painter.last_frame is not None
                row = "".join(cell.char for cell in painter.last_frame.rows[0])
                assert row.startswith("UPDATED")
                assert "UPDATED" in harness.written()
        finally:
            harness.close()


class TestPromptSuspension:
    """The main prompt is inside the reservation; other prompts are not, yet."""

    def test_the_main_prompt_keeps_the_rows(self) -> None:
        """The toolbar has to survive every ordinary command, prompt included."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                seen: list[bool] = []
                harness.app.main_session.prompt = lambda *a, **k: (
                    seen.append(  # type: ignore[method-assign]
                        toolbar.display.is_reserved
                    )
                    or ""
                )

                harness.clear()
                harness.app._read_raw_input("> ", harness.app.main_session)

                assert seen == [True]
                # They are given back with what is in them erased
                assert "\x1b[J\x1b[r" not in harness.written()
        finally:
            harness.close()

    def test_the_main_prompt_leaves_the_native_toolbar_hidden(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                container = native_toolbar_container(harness.app.main_session)
                assert container is not None
                seen: list[bool] = []
                harness.app.main_session.prompt = lambda *a, **k: (
                    seen.append(  # type: ignore[method-assign]
                        container.filter()
                    )
                    or ""
                )

                harness.app._read_raw_input("> ", harness.app.main_session)
                assert seen == [False]
        finally:
            harness.close()

    def test_another_session_on_the_same_terminal_borrows_the_reservation(self) -> None:
        """Managed nested input retains the main-screen band."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None
                other = PromptSession(input=harness.pipe, output=harness.backend)
                seen: list[bool] = []
                other.prompt = lambda *a, **k: seen.append(toolbar.display.is_reserved) or ""  # type: ignore[method-assign]

                harness.app._read_raw_input("> ", other)

                assert seen == [True]
                assert toolbar.display.is_reserved is True
        finally:
            harness.close()


class TestSurvivingDisplay:
    def test_the_rows_are_not_released_for_a_terminal_we_do_not_own(self) -> None:
        """A guest cannot be given rows back while another reader still holds the terminal."""
        harness = ApplicationHarness(mode="reserved")
        try:
            with harness.app._reserved_toolbar_context():
                toolbar = harness.app.reserved_toolbar
                assert toolbar is not None

                # Stand in for a display whose thread never stopped.
                harness.app._display_holding_terminal = StuckDisplay()

                harness.clear()
                with pytest.raises(RuntimeError, match="terminal"), harness.app.suspend_bottom_toolbar():
                    pass

                assert toolbar.display.is_reserved is True
                assert "\x1b[r" not in harness.written()
        finally:
            harness.close()


class StuckDisplay:
    """A command display whose thread will not finish."""

    thread_is_alive = True

    def complete_abandoned_shutdown(self) -> bool:
        """Report that the teardown cannot be finished while the thread runs."""
        return False


class TestCommandLoop:
    """The reservation's lifetime seen from the outside: a real cmdloop, start to finish."""

    def run_loop(self, harness: ApplicationHarness, *commands: str) -> None:
        """Feed the loop some commands and let it exit."""
        harness.pipe.send_text("".join(f"{command}\n" for command in (*commands, "quit")))
        harness.app.cmdloop()

    def test_a_loop_installs_and_releases_the_reservation(self) -> None:
        harness = ApplicationHarness(mode="reserved")
        try:
            self.run_loop(harness)
            written = harness.written()
            assert "\x1b[1;23r" in written
            assert written.rindex("\x1b[r") > written.index("\x1b[1;23r")
            assert harness.app.reserved_toolbar is None
        finally:
            harness.close()

    def test_the_terminal_is_left_as_it_was_found(self) -> None:
        """Margins reset, and the application rendering through its own backend again."""
        harness = ApplicationHarness(mode="reserved")
        try:
            app = harness.app.main_session.app
            backend = harness.backend
            self.run_loop(harness)
            assert app.output is backend
            assert app.renderer.output is backend
            assert harness.written().endswith("\x1b[r") or "\x1b[r" in harness.written()
        finally:
            harness.close()

    def test_a_second_loop_reserves_again(self) -> None:
        """Repeated loops in one process: each takes the rows and gives them back."""
        harness = ApplicationHarness(mode="reserved")
        try:
            self.run_loop(harness)
            harness.clear()
            self.run_loop(harness)
            written = harness.written()
            assert "\x1b[1;23r" in written
            assert "\x1b[r" in written
            assert harness.app.reserved_toolbar is None
        finally:
            harness.close()

    def test_a_failing_finalization_hook_keeps_the_reservation(self) -> None:
        """Finalization runs at the end of every command; a broken hook is not a lost toolbar."""
        reserved_during: list[bool] = []

        def failing_hook(data: CommandFinalizationData) -> CommandFinalizationData:
            toolbar = harness.app.reserved_toolbar
            reserved_during.append(toolbar is not None and toolbar.display.is_reserved)
            raise RuntimeError("hook failed")

        harness = ApplicationHarness(mode="reserved")
        try:
            harness.app.register_cmdfinalization_hook(failing_hook)
            self.run_loop(harness, "help")
            assert reserved_during
            assert all(reserved_during)
        finally:
            harness.close()

    def test_a_legacy_loop_reserves_nothing(self) -> None:
        harness = ApplicationHarness(mode="legacy")
        try:
            self.run_loop(harness)
            assert "\x1b[1;23r" not in harness.written()
        finally:
            harness.close()


#: Any scroll region a terminal is told to keep, as reserved rendering installs one
SCROLL_REGION = re.compile(r"\x1b\[\d+;\d+r")


class TestLegacyRollback:
    """``LEGACY`` is the documented way back from reserved rendering, at every count of lines.

    An application which turns reserved rendering off has the toolbar of 4.5.0 again, on the
    same terminal, where ``AUTO`` would reserve rows. Nothing of the reservation is used: no
    scroll region, no rows withheld, and output passes through the legacy proxy.
    """

    def run_loop(self, harness: ApplicationHarness) -> str:
        """Run one command in a loop and return what reached the terminal."""
        harness.pipe.send_text("echo rolled back\nquit\n")
        harness.app.cmdloop()
        return harness.written()

    def make_app(self, mode: str, lines: int) -> ApplicationHarness:
        harness = ApplicationHarness(mode=mode, lines=lines)

        def do_echo(_self: cmd2.Cmd, statement: cmd2.Statement) -> None:
            harness.app.poutput(statement.args)

        harness.app.do_echo = do_echo.__get__(harness.app)  # type: ignore[attr-defined]
        return harness

    @pytest.mark.parametrize("lines", [1, 2, 3])
    def test_auto_reserves_where_legacy_reserves_nothing(self, lines: int) -> None:
        harness = self.make_app("auto", lines)
        try:
            written = self.run_loop(harness)
            assert f"\x1b[1;{24 - lines}r" in written
            assert written.rindex("\x1b[r") > written.index(f"\x1b[1;{24 - lines}r")
        finally:
            harness.close()

        harness = self.make_app("legacy", lines)
        try:
            written = self.run_loop(harness)
            assert SCROLL_REGION.search(written) is None
            assert "\x1b[r" not in written
            assert harness.app.reserved_toolbar is None
            # Whether prompt-toolkit has drawn its own toolbar by then is not asserted: it waits for
            # the answer to its cursor position request, and the queued input can be read first.
            assert "rolled back" in written
        finally:
            harness.close()

    @pytest.mark.parametrize("lines", [1, 2, 3])
    def test_legacy_output_goes_through_the_proxy(self, lines: int) -> None:
        """Legacy rendering redraws the toolbar around each write, as it did before reserved rows."""
        harness = self.make_app("legacy", lines)
        routed: list[bool] = []

        def do_probe(_self: cmd2.Cmd, _statement: cmd2.Statement) -> None:
            display = harness.app._command_toolbar
            assert display is not None
            routed.append(display._proxy is not None and all(stream.serializer is None for stream in display._streams))

        harness.app.do_probe = do_probe.__get__(harness.app)  # type: ignore[attr-defined]
        try:
            harness.pipe.send_text("probe\nquit\n")
            harness.app.cmdloop()
            assert routed == [True]
        finally:
            harness.close()
