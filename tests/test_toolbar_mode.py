"""Tests for the bottom toolbar's modes, and for how ``Cmd`` takes one."""

import sys

import pytest

import cmd2
from cmd2.toolbar_mode import ToolbarMode, _validate_reserved_lines, _validate_toolbar_mode


class TestValidation:
    @pytest.mark.parametrize("mode", list(ToolbarMode))
    def test_every_mode_is_accepted(self, mode: ToolbarMode) -> None:
        assert _validate_toolbar_mode(mode) is mode

    @pytest.mark.parametrize("mode", [member.value for member in ToolbarMode])
    def test_the_plain_string_is_accepted_too(self, mode: str) -> None:
        """The members are strings, so a caller who writes one gets the member back."""
        assert _validate_toolbar_mode(mode) is ToolbarMode(mode)

    def test_an_unknown_mode_names_the_ones_that_exist(self) -> None:
        with pytest.raises(ValueError, match=r"auto.*legacy.*reserved"):
            _validate_toolbar_mode("pinned")

    def test_the_available_modes(self) -> None:
        assert {member.value for member in ToolbarMode} == {"off", "auto", "reserved", "legacy"}

    def test_a_mode_is_its_own_string(self) -> None:
        """Nothing that compared these to strings before has to change."""
        assert ToolbarMode.RESERVED == "reserved"


class TestConstructorWiring:
    def test_the_default_is_off(self) -> None:
        """No toolbar is configured unless the caller selects an enabled mode."""
        assert cmd2.Cmd(allow_cli_args=False).bottom_toolbar_mode is ToolbarMode.OFF

    @pytest.mark.parametrize("mode", list(ToolbarMode))
    def test_a_requested_mode_is_remembered(self, mode: ToolbarMode) -> None:
        app = cmd2.Cmd(allow_cli_args=False, bottom_toolbar_mode=mode)
        assert app.bottom_toolbar_mode is mode
        assert (app.main_session.bottom_toolbar is not None) is (mode is not ToolbarMode.OFF)
        # Windows has the built-in pager without a toolbar too
        assert app.use_builtin_pager is (mode is not ToolbarMode.OFF or sys.platform.startswith("win"))

    def test_a_mode_given_as_a_string_is_remembered_as_the_member(self) -> None:
        """Existing calls pass strings; they get the same behaviour and a real member back."""
        app = cmd2.Cmd(allow_cli_args=False, bottom_toolbar_mode="reserved")
        assert app.bottom_toolbar_mode is ToolbarMode.RESERVED

    def test_the_enum_is_importable_from_the_package(self) -> None:
        assert cmd2.ToolbarMode is ToolbarMode

    def test_an_unknown_mode_is_rejected_at_construction(self) -> None:
        """Not at the first prompt: a typo should fail where it was written."""
        with pytest.raises(ValueError, match="pinned"):
            cmd2.Cmd(allow_cli_args=False, bottom_toolbar_mode="pinned")

    def test_the_mode_is_read_only(self) -> None:
        app = cmd2.Cmd(allow_cli_args=False)
        with pytest.raises(AttributeError):
            app.bottom_toolbar_mode = "reserved"  # type: ignore[misc]


class TestValidateReservedLines:
    @pytest.mark.parametrize("lines", [0, 1, 2, 3])
    def test_every_offered_count_is_accepted(self, lines: int) -> None:
        assert _validate_reserved_lines(lines) == lines

    @pytest.mark.parametrize("lines", [-1, 4, 100])
    def test_a_count_out_of_range_is_rejected(self, lines: int) -> None:
        with pytest.raises(ValueError, match=rf"bottom_toolbar_reserved_lines.* 0 to 3, not {lines}"):
            _validate_reserved_lines(lines)

    @pytest.mark.parametrize("lines", [True, False, 1.0, "1", None])
    def test_anything_but_an_integer_is_rejected(self, lines: object) -> None:
        """A bool counts as an int in Python, but True is no number of lines."""
        with pytest.raises(TypeError, match="bottom_toolbar_reserved_lines must be an integer"):
            _validate_reserved_lines(lines)


class TestReservedLinesWiring:
    def test_the_default_is_one_line_and_no_toolbar(self) -> None:
        app = cmd2.Cmd(allow_cli_args=False)
        assert app.bottom_toolbar_reserved_lines == 1
        assert app.bottom_toolbar_mode is ToolbarMode.OFF

    @pytest.mark.parametrize("lines", [1, 2, 3])
    @pytest.mark.parametrize("mode", list(ToolbarMode))
    def test_a_count_of_lines_leaves_the_mode_alone(self, mode: ToolbarMode, lines: int) -> None:
        """Asking for lines does not turn on a toolbar which is off."""
        app = cmd2.Cmd(allow_cli_args=False, bottom_toolbar_mode=mode, bottom_toolbar_reserved_lines=lines)
        assert app.bottom_toolbar_reserved_lines == lines
        assert app.bottom_toolbar_mode is mode
        assert (app.main_session.bottom_toolbar is not None) is (mode is not ToolbarMode.OFF)

    @pytest.mark.parametrize("mode", list(ToolbarMode))
    def test_no_lines_is_no_toolbar_in_any_mode(self, mode: ToolbarMode) -> None:
        app = cmd2.Cmd(allow_cli_args=False, bottom_toolbar_mode=mode, bottom_toolbar_reserved_lines=0)
        assert app.bottom_toolbar_reserved_lines == 0
        assert app.bottom_toolbar_mode is ToolbarMode.OFF
        assert app.main_session.bottom_toolbar is None
        # Not turned on by the toolbar, that is. Windows has it anyway.
        assert app.use_builtin_pager is sys.platform.startswith("win")

    def test_a_mode_which_does_not_exist_is_rejected_with_no_lines_too(self) -> None:
        with pytest.raises(ValueError, match="pinned"):
            cmd2.Cmd(allow_cli_args=False, bottom_toolbar_mode="pinned", bottom_toolbar_reserved_lines=0)

    @pytest.mark.parametrize(("lines", "error"), [(4, ValueError), (True, TypeError)])
    def test_a_bad_count_is_rejected_at_construction(self, lines: int, error: type[Exception]) -> None:
        """Even with the toolbar off: the mistake should show where it was made."""
        with pytest.raises(error, match="bottom_toolbar_reserved_lines"):
            cmd2.Cmd(allow_cli_args=False, bottom_toolbar_reserved_lines=lines)

    def test_the_count_is_read_only(self) -> None:
        app = cmd2.Cmd(allow_cli_args=False)
        with pytest.raises(AttributeError):
            app.bottom_toolbar_reserved_lines = 2  # type: ignore[misc]
