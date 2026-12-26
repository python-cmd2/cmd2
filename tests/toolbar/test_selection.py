"""Tests for choosing between reserved and legacy toolbar rendering.

Selection is deliberately conservative and deliberately loud. ``auto`` falls back to legacy
rendering for anything it has not qualified, because a wrong guess corrupts the user's screen
rather than merely rendering poorly; ``reserved`` refuses to start rather than silently giving
the caller the legacy behaviour they asked it not to use.
"""

import importlib.metadata
from importlib.metadata import PackageNotFoundError

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from cmd2.toolbar import selection
from cmd2.toolbar.reserved_output import ReservedOutput
from cmd2.toolbar.selection import QUALIFIED_PROMPT_TOOLKIT_VERSIONS, dependency_capability, select_toolbar_mode
from cmd2.toolbar.terminal_display import TerminalDisplay
from cmd2.toolbar_mode import ToolbarMode
from tests.conftest import prompt_toolkit_candidate

from .support import TtyStringIO


def qualified_output() -> Vt100_Output:
    """Build a backend the reservation is qualified for."""
    return Vt100_Output(TtyStringIO(), lambda: Size(rows=24, columns=80))


def terminal_output(term: str) -> Vt100_Output:
    """Build a qualified backend for a terminal which declares its own type."""
    return Vt100_Output(TtyStringIO(), lambda: Size(rows=24, columns=80), term=term)


class TestDependencyQualification:
    def test_the_installed_prompt_toolkit_is_the_qualified_one(self) -> None:
        """A dependency upgrade must fail here rather than quietly rendering differently.

        The upgrade-candidate lane installs an unqualified version on purpose, and treats it as
        qualified for its run. There this checks that the candidate is what was installed.
        """
        supported, reason = dependency_capability()
        assert supported is True, reason
        candidate = prompt_toolkit_candidate()
        if candidate is not None:
            assert importlib.metadata.version("prompt_toolkit") == candidate

    def test_only_exactly_qualified_versions_count(self) -> None:
        """The package requirement stays a range; qualification does not follow it."""
        candidate = prompt_toolkit_candidate()
        released = QUALIFIED_PROMPT_TOOLKIT_VERSIONS - {candidate}
        assert frozenset({"3.0.53"}) == released

    def test_an_unqualified_version_is_reported_with_its_number(self) -> None:
        supported, reason = dependency_capability("3.0.99")
        assert supported is False
        assert "3.0.99" in reason

    def test_missing_package_metadata_is_unqualified(self, monkeypatch) -> None:
        """A frozen or vendored application may have no metadata to read the version from."""

        def missing(name: str) -> str:
            raise PackageNotFoundError(name)

        monkeypatch.setattr(selection, "_installed_version", missing)
        supported, reason = dependency_capability()
        assert supported is False
        assert "cannot be determined" in reason

        # auto falls back rather than failing the command loop.
        mode, reason = select_toolbar_mode("auto", qualified_output(), toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.LEGACY
        assert "cannot be determined" in reason


class TestAutomaticSelection:
    def test_a_qualified_terminal_selects_reserved(self) -> None:
        mode, reason = select_toolbar_mode("auto", qualified_output(), toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.RESERVED
        assert reason == ""

    def test_an_unqualified_backend_falls_back(self) -> None:
        mode, reason = select_toolbar_mode("auto", DummyOutput(), toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.LEGACY
        assert "dummy output" in reason

    def test_an_unqualified_dependency_falls_back(self) -> None:
        mode, reason = select_toolbar_mode(
            "auto", qualified_output(), toolbar_enabled=True, interactive=True, version="3.0.99"
        )
        assert mode is ToolbarMode.LEGACY
        assert "3.0.99" in reason

    def test_a_terminal_which_reports_no_cursor_falls_back(self, monkeypatch) -> None:
        """Whatever erases the screen, such as Ctrl-L, has to be followed by finding the cursor again."""
        monkeypatch.setenv("PROMPT_TOOLKIT_NO_CPR", "1")
        output = terminal_output("xterm-256color")
        mode, reason = select_toolbar_mode("auto", output, toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.LEGACY
        assert "does not report" in reason
        with pytest.raises(ValueError, match="does not report"):
            select_toolbar_mode("reserved", output, toolbar_enabled=True, interactive=True)

    def test_a_console_which_says_where_its_cursor_is_needs_no_report(self, monkeypatch) -> None:
        """The Windows output answers no request, since the console API tells at once."""
        monkeypatch.setenv("PROMPT_TOOLKIT_NO_CPR", "1")
        output = terminal_output("xterm-256color")
        monkeypatch.setattr(output, "get_rows_below_cursor_position", lambda: 3)
        mode, _ = select_toolbar_mode("auto", output, toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.RESERVED

    def test_an_output_whose_rows_are_reserved_already_falls_back(self) -> None:
        """An application started by another one's command is given the output of that one."""
        backend = qualified_output()
        output = ReservedOutput(backend, TerminalDisplay(backend))
        mode, reason = select_toolbar_mode("auto", output, toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.LEGACY
        assert "another application" in reason
        with pytest.raises(ValueError, match="another application"):
            select_toolbar_mode("reserved", output, toolbar_enabled=True, interactive=True)

    def test_a_disabled_toolbar_falls_back(self) -> None:
        """With no toolbar there is nothing to reserve a row for."""
        mode, reason = select_toolbar_mode("auto", qualified_output(), toolbar_enabled=False, interactive=True)
        assert mode is ToolbarMode.LEGACY
        assert "toolbar" in reason

    def test_a_non_interactive_session_falls_back(self) -> None:
        """Redirected output has no terminal to reserve rows in."""
        mode, reason = select_toolbar_mode("auto", qualified_output(), toolbar_enabled=True, interactive=False)
        assert mode is ToolbarMode.LEGACY
        assert "interactive" in reason

    @pytest.mark.parametrize("term", ["dumb", "unknown", "DUMB"])
    def test_a_dumb_terminal_falls_back(self, term: str) -> None:
        """A dumb terminal shows scroll margins and cursor addressing as text instead of obeying them."""
        mode, reason = select_toolbar_mode("auto", terminal_output(term), toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.LEGACY
        assert term in reason

    def test_a_dumb_terminal_named_only_by_the_environment_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An output that names no terminal type reads TERM, as prompt-toolkit's own outputs do."""
        monkeypatch.setenv("TERM", "dumb")
        mode, reason = select_toolbar_mode("auto", qualified_output(), toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.LEGACY
        assert "dumb" in reason

    def test_an_output_terminal_type_takes_precedence_over_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The type an output was created for is the one it writes to, as for its cursor position reports."""
        monkeypatch.setenv("TERM", "dumb")
        mode, reason = select_toolbar_mode("auto", terminal_output("xterm-256color"), toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.RESERVED
        assert reason == ""


class TestForcedModes:
    @pytest.mark.parametrize("requested", [ToolbarMode.OFF, ToolbarMode.LEGACY])
    def test_modes_without_reservations_need_no_qualification(self, requested: ToolbarMode) -> None:
        mode, reason = select_toolbar_mode(
            requested, DummyOutput(), toolbar_enabled=False, interactive=False, layout_supported=False, version="0"
        )
        assert mode is requested
        assert reason == ""

    def test_reserved_is_selected_when_everything_qualifies(self) -> None:
        mode, _reason = select_toolbar_mode("reserved", qualified_output(), toolbar_enabled=True, interactive=True)
        assert mode is ToolbarMode.RESERVED

    def test_forcing_reserved_on_an_unqualified_backend_is_an_error(self) -> None:
        """Falling back silently would give the caller the behaviour they ruled out."""
        with pytest.raises(ValueError, match="dummy output"):
            select_toolbar_mode("reserved", DummyOutput(), toolbar_enabled=True, interactive=True)

    def test_forcing_reserved_on_an_unqualified_dependency_is_an_error(self) -> None:
        with pytest.raises(ValueError, match=r"3\.0\.99"):
            select_toolbar_mode("reserved", qualified_output(), toolbar_enabled=True, interactive=True, version="3.0.99")

    def test_forcing_reserved_without_a_toolbar_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="toolbar"):
            select_toolbar_mode("reserved", qualified_output(), toolbar_enabled=False, interactive=True)

    def test_forcing_reserved_without_a_terminal_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="interactive"):
            select_toolbar_mode("reserved", qualified_output(), toolbar_enabled=True, interactive=False)

    def test_forcing_reserved_on_a_dumb_terminal_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="dumb"):
            select_toolbar_mode("reserved", terminal_output("dumb"), toolbar_enabled=True, interactive=True)

    def test_an_unknown_mode_is_rejected_before_anything_is_inspected(self) -> None:
        with pytest.raises(ValueError, match="pinned"):
            select_toolbar_mode("pinned", qualified_output(), toolbar_enabled=True, interactive=True)


class TestLayoutPrerequisite:
    def test_an_unrecognized_layout_falls_back_under_auto(self) -> None:
        """Reserved rendering has to hide the native toolbar, and cannot find it here."""
        mode, reason = select_toolbar_mode(
            "auto", qualified_output(), toolbar_enabled=True, interactive=True, layout_supported=False
        )
        assert mode is ToolbarMode.LEGACY
        assert "layout" in reason

    def test_forcing_reserved_on_an_unrecognized_layout_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="layout"):
            select_toolbar_mode("reserved", qualified_output(), toolbar_enabled=True, interactive=True, layout_supported=False)
