"""Unit testing for cmd2/rich_utils.py module"""

import sys
from typing import Any
from unittest import mock

import pytest
import rich.box
from pytest_mock import MockerFixture
from rich.console import Console
from rich.table import Table
from rich.text import Text

from cmd2 import (
    Cmd2ArgumentParser,
    Color,
)
from cmd2 import rich_utils as ru

# The function itself. The suite replaces the module's, so that no test depends on the console it is run in.
from cmd2.rich_utils import _windows_console_processes_escapes as ask_the_console

from .conftest import with_ansi_style


def test_cmd2_base_console() -> None:
    # Test the keyword arguments which are not allowed.
    with pytest.raises(TypeError) as excinfo:
        ru.Cmd2BaseConsole(color_system="auto")
    assert "color_system" in str(excinfo.value)

    with pytest.raises(TypeError) as excinfo:
        ru.Cmd2BaseConsole(force_terminal=True)
    assert "force_terminal" in str(excinfo.value)

    with pytest.raises(TypeError) as excinfo:
        ru.Cmd2BaseConsole(force_interactive=True)
    assert "force_interactive" in str(excinfo.value)

    with pytest.raises(TypeError) as excinfo:
        ru.Cmd2BaseConsole(theme=None)
    assert "theme" in str(excinfo.value)


def test_indented_text() -> None:
    console = Console(width=20)

    # With an indention of 10, text will be evenly split across two lines.
    text = "A" * 20
    level = 10
    indented_text = ru.indent(text, level)

    with console.capture() as capture:
        console.print(indented_text)
    result = capture.get().splitlines()

    padding = " " * level
    expected_line = padding + ("A" * 10)
    assert result[0] == expected_line
    assert result[1] == expected_line


def test_indented_table() -> None:
    console = Console()

    level = 2
    table = Table("Column", box=rich.box.ASCII)
    table.add_row("Some Data")
    indented_table = ru.indent(table, level)

    with console.capture() as capture:
        console.print(indented_table)
    result = capture.get().splitlines()

    padding = " " * level
    assert result[0].startswith(padding + "+-----------+")
    assert result[1].startswith(padding + "| Column    |")
    assert result[2].startswith(padding + "|-----------|")
    assert result[3].startswith(padding + "| Some Data |")
    assert result[4].startswith(padding + "+-----------+")


@pytest.mark.parametrize(
    ("rich_text", "string"),
    [
        (Text("Hello"), "Hello"),
        (Text("Hello\n"), "Hello\n"),
        # Test standard color support
        (Text("Standard", style="blue"), "\x1b[34mStandard\x1b[0m"),
        # Test 256-color support
        (Text("256-color", style=Color.NAVY_BLUE), "\x1b[38;5;17m256-color\x1b[0m"),
        # Test 24-bit color (TrueColor) support
        (Text("TrueColor", style="#123456"), "\x1b[38;2;18;52;86mTrueColor\x1b[0m"),
    ],
)
def test_rich_text_to_string(rich_text: Text, string: str) -> None:
    assert ru.rich_text_to_string(rich_text) == string


def test_rich_text_to_string_type_error() -> None:
    with pytest.raises(TypeError) as excinfo:
        ru.rich_text_to_string("not a Text object")  # type: ignore[arg-type]
    assert "rich_text_to_string() expected a rich.text.Text object, but got str" in str(excinfo.value)


def test_cmd2_base_console_print(mocker: MockerFixture) -> None:
    """Test that Cmd2BaseConsole.print() calls prepare_objects_for_rendering()."""
    # Mock prepare_objects_for_rendering to return a specific value
    prepared_val = ("prepared",)
    mock_prepare = mocker.patch("cmd2.rich_utils.prepare_objects_for_rendering", return_value=prepared_val)

    # Mock the superclass print() method
    mock_super_print = mocker.patch("rich.console.Console.print")

    console = ru.Cmd2BaseConsole()
    console.print("hello")

    # Verify that prepare_objects_for_rendering() was called with the input objects
    mock_prepare.assert_called_once_with("hello")

    # Verify that the superclass print() method was called with the prepared objects
    args, _ = mock_super_print.call_args
    assert args == prepared_val


def test_cmd2_base_console_log(mocker: MockerFixture) -> None:
    """Test that Cmd2BaseConsole.log() calls prepare_objects_for_rendering() and increments _stack_offset."""
    # Mock prepare_objects_for_rendering to return a specific value
    prepared_val = ("prepared",)
    mock_prepare = mocker.patch("cmd2.rich_utils.prepare_objects_for_rendering", return_value=prepared_val)

    # Mock the superclass log() method
    mock_super_log = mocker.patch("rich.console.Console.log")

    console = ru.Cmd2BaseConsole()
    console.log("test", _stack_offset=2)

    # Verify that prepare_objects_for_rendering() was called with the input objects
    mock_prepare.assert_called_once_with("test")

    # Verify that the superclass log() method was called with the prepared objects
    # and that the stack offset was correctly incremented.
    args, kwargs = mock_super_log.call_args
    assert args == prepared_val
    assert kwargs["_stack_offset"] == 3


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_cmd2_base_console_init_always_interactive_true() -> None:
    """Test Cmd2BaseConsole initialization when ALLOW_STYLE is ALWAYS and is_interactive is True."""
    with (
        mock.patch("rich.console.Console.__init__", return_value=None) as mock_base_init,
        mock.patch("cmd2.rich_utils.Console", autospec=True) as mock_detect_console_class,
    ):
        mock_detect_console = mock_detect_console_class.return_value
        mock_detect_console.is_interactive = True

        ru.Cmd2BaseConsole()

        # Verify arguments passed to super().__init__
        _, kwargs = mock_base_init.call_args
        assert kwargs["color_system"] == "truecolor"
        assert kwargs["force_terminal"] is True
        assert kwargs["force_interactive"] is True


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_cmd2_base_console_init_always_interactive_false() -> None:
    """Test Cmd2BaseConsole initialization when ALLOW_STYLE is ALWAYS and is_interactive is False."""
    with (
        mock.patch("rich.console.Console.__init__", return_value=None) as mock_base_init,
        mock.patch("cmd2.rich_utils.Console", autospec=True) as mock_detect_console_class,
    ):
        mock_detect_console = mock_detect_console_class.return_value
        mock_detect_console.is_interactive = False

        ru.Cmd2BaseConsole()

        _, kwargs = mock_base_init.call_args
        assert kwargs["color_system"] == "truecolor"
        assert kwargs["force_terminal"] is True
        assert kwargs["force_interactive"] is False


@with_ansi_style(ru.AllowStyle.TERMINAL)
def test_cmd2_base_console_init_terminal_true() -> None:
    """Test Cmd2BaseConsole initialization when ALLOW_STYLE is TERMINAL and it is a terminal."""
    with (
        mock.patch("rich.console.Console.__init__", return_value=None) as mock_base_init,
        mock.patch("cmd2.rich_utils.Console", autospec=True) as mock_detect_console_class,
    ):
        mock_detect_console = mock_detect_console_class.return_value
        mock_detect_console.is_terminal = True

        ru.Cmd2BaseConsole()

        _, kwargs = mock_base_init.call_args
        assert kwargs["color_system"] == "truecolor"
        assert kwargs["force_terminal"] is None
        assert kwargs["force_interactive"] is None


@with_ansi_style(ru.AllowStyle.TERMINAL)
def test_cmd2_base_console_init_terminal_false() -> None:
    """Test Cmd2BaseConsole initialization when ALLOW_STYLE is TERMINAL and it is not a terminal."""
    with (
        mock.patch("rich.console.Console.__init__", return_value=None) as mock_base_init,
        mock.patch("cmd2.rich_utils.Console", autospec=True) as mock_detect_console_class,
    ):
        mock_detect_console = mock_detect_console_class.return_value
        mock_detect_console.is_terminal = False

        ru.Cmd2BaseConsole()

        _, kwargs = mock_base_init.call_args
        assert kwargs["color_system"] is None
        assert kwargs["force_terminal"] is None
        assert kwargs["force_interactive"] is None


@with_ansi_style(ru.AllowStyle.NEVER)
def test_cmd2_base_console_init_never() -> None:
    """Test Cmd2BaseConsole initialization when ALLOW_STYLE is NEVER."""
    with mock.patch("rich.console.Console.__init__", return_value=None) as mock_base_init:
        ru.Cmd2BaseConsole()

        _, kwargs = mock_base_init.call_args
        assert kwargs["color_system"] is None
        assert kwargs["force_terminal"] is False
        assert kwargs["force_interactive"] is None


def fake_console_api(mode: int | None, *, changeable: bool = True) -> mock.Mock:
    """What the Windows API has for reading and changing the output mode of a console.

    Its mode is the console's mode now, or None where standard output is no console, and asked_for
    records each mode it was asked to change to.
    """
    kernel32 = mock.Mock(mode=mode, asked_for=[])

    def get_console_mode(handle: Any, pointer: Any) -> int:
        if kernel32.mode is None:
            return 0
        pointer.contents.value = kernel32.mode
        return 1

    def set_console_mode(handle: Any, new_mode: int) -> int:
        kernel32.asked_for.append(new_mode)
        if not changeable:
            return 0
        kernel32.mode = new_mode
        return 1

    kernel32.GetStdHandle.return_value = 7
    kernel32.GetConsoleMode.side_effect = get_console_mode
    kernel32.SetConsoleMode.side_effect = set_console_mode
    return kernel32


@pytest.mark.parametrize(
    ("api", "processes", "asked_for", "mode"),
    [
        pytest.param(fake_console_api(0x7), True, [], 0x7, id="a console which already does"),
        pytest.param(fake_console_api(0x3), True, [0x7], 0x7, id="a console which can, such as conhost"),
        pytest.param(fake_console_api(0x3, changeable=False), False, [0x7], 0x3, id="a legacy console, which cannot"),
        pytest.param(fake_console_api(None), False, [], None, id="output which is no console"),
    ],
)
def test_windows_console_is_asked_to_process_escape_sequences(api, processes, asked_for, mode) -> None:
    """A console which can process escape sequences is told to, and is left as it is otherwise."""
    assert ask_the_console(api) is processes
    api.GetStdHandle.assert_called_once_with(-11)
    assert api.asked_for == asked_for
    assert api.mode == mode


def test_no_windows_console_processes_escape_sequences_without_a_windows_api(monkeypatch) -> None:
    """There is none on other platforms, whatever sys.platform says: tests set it to try what Windows does."""
    import ctypes

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(ctypes, "windll", raising=False)
    assert ask_the_console() is False


@pytest.mark.parametrize(
    ("processes", "legacy"),
    [
        pytest.param(True, False, id="a console which processes escape sequences is not a legacy one"),
        pytest.param(False, True, id="what Rich decided stands for one which does not"),
    ],
)
def test_cmd2_base_console_is_legacy_only_while_the_console_processes_no_escape_sequences(
    monkeypatch, processes, legacy
) -> None:
    """Rich decides once, with its first console, whether the Windows console is a legacy one.

    In conhost that is before anything has asked it to process escape sequences. Rich then sets styles
    with calls to the console around each write, which color nothing when the text is written later,
    as it is while the bottom toolbar is running during a command.
    """
    monkeypatch.setattr("rich.console.detect_legacy_windows", lambda: True)
    monkeypatch.setattr(ru, "_windows_console_processes_escapes", lambda: processes)
    console = ru.Cmd2BaseConsole(file=sys.stdout, markup=True)
    assert console.legacy_windows is legacy
    assert console.matches_config(file=sys.stdout, markup=True)


def test_cmd2_base_console_is_as_legacy_as_it_is_told_to_be(monkeypatch) -> None:
    monkeypatch.setattr(ru, "_windows_console_processes_escapes", mock.Mock(side_effect=AssertionError("asked")))
    assert ru.Cmd2BaseConsole(legacy_windows=True).legacy_windows is True
    assert ru.Cmd2BaseConsole(legacy_windows=False).legacy_windows is False


def test_cmd2_base_console_decides_for_itself_when_it_is_told_nothing(monkeypatch) -> None:
    """None is what Rich takes for no answer, so it is one for cmd2 too."""
    monkeypatch.setattr("rich.console.detect_legacy_windows", lambda: True)
    monkeypatch.setattr(ru, "_windows_console_processes_escapes", lambda: True)
    console = ru.Cmd2BaseConsole(legacy_windows=None)
    assert console.legacy_windows is False
    assert console.matches_config(file=None, legacy_windows=None)


@with_ansi_style(ru.AllowStyle.TERMINAL)
def test_cmd2_base_console_asks_the_console_before_rich_looks_at_it(monkeypatch) -> None:
    """Rich decides with the first console it makes, for every console made without being told.

    A console of the application's own, or one of Rich's such as a progress bar's, is made that way. So
    the console is asked to process escape sequences before the first one is made, which can be the one
    Cmd2BaseConsole makes to find out whether its file is a terminal.
    """
    events = []
    monkeypatch.setattr(ru, "_windows_console_processes_escapes", lambda: events.append("asked") or True)
    with (
        mock.patch("rich.console.Console.__init__", return_value=None),
        mock.patch("cmd2.rich_utils.Console", side_effect=lambda **kwargs: events.append("console made") or mock.Mock()),
    ):
        ru.Cmd2BaseConsole()
    assert events == ["asked", "console made"]


@pytest.mark.parametrize(
    ("processes", "width"),
    [
        pytest.param(True, 80, id="a console which processes escape sequences is as wide as its window"),
        pytest.param(False, 79, id="Rich keeps out of the last column of a legacy one"),
    ],
)
def test_console_width_is_the_width_cmd2_prints_at(monkeypatch, processes, width) -> None:
    """Text aligned to the console's width ends where output as wide as the console does."""
    monkeypatch.setattr("rich.console.detect_legacy_windows", lambda: True)
    monkeypatch.setattr(ru, "_windows_console_processes_escapes", lambda: processes)
    assert ru.Cmd2BaseConsole().width == width
    assert ru.console_width() == width


@pytest.mark.parametrize(
    ("processes", "linked"),
    [
        pytest.param(True, True, id="a console which processes escape sequences shows links"),
        pytest.param(False, False, id="a legacy one does not"),
    ],
)
def test_rich_text_to_string_renders_as_cmd2_prints(monkeypatch, processes, linked) -> None:
    monkeypatch.setattr("rich.console.detect_legacy_windows", lambda: True)
    monkeypatch.setattr(ru, "_windows_console_processes_escapes", lambda: processes)
    string = ru.rich_text_to_string(Text("docs", style="link https://example.com"))
    assert ("\x1b]8;" in string) is linked
    assert "docs" in string


def test_text_group_in_parser(capsys: pytest.CaptureFixture[str]) -> None:
    """Print a TextGroup with argparse."""
    parser = Cmd2ArgumentParser(prog="test")
    parser.epilog = ru.TextGroup("Notes", "Some text")

    # Render help
    parser.print_help()
    out, _ = capsys.readouterr()

    assert "Notes:" in out
    assert "  Some text" in out


def test_formatter_init_mutually_exclusive() -> None:
    """Test that providing both file and console to Cmd2HelpFormatter raises TypeError."""
    with pytest.raises(TypeError, match="cannot provide both 'file' and 'console' arguments"):
        ru.Cmd2HelpFormatter(prog="test", file=sys.stdout, console=ru.Cmd2RichArgparseConsole())


def test_formatter_lazy_console_with_file() -> None:
    """Test that Cmd2HelpFormatter lazily creates a console bound to the provided file."""
    import io

    buf = io.StringIO()
    formatter = ru.Cmd2HelpFormatter(prog="test", file=buf)

    # Console should not be created yet
    assert formatter._console is None

    # Accessing console should create it bound to buf
    console = formatter.console
    assert isinstance(console, ru.Cmd2RichArgparseConsole)
    assert console.file is buf


def test_formatter_console_setter() -> None:
    formatter = ru.Cmd2HelpFormatter(prog="test")
    new_console = ru.Cmd2RichArgparseConsole()
    formatter.console = new_console
    assert formatter._console is new_console


def test_formatter_console_setter_clears_file() -> None:
    """Test that setting console explicitly clears the internal file stream."""
    import io

    buf = io.StringIO()
    formatter = ru.Cmd2HelpFormatter(prog="test", file=buf)

    new_console = ru.Cmd2RichArgparseConsole()
    formatter.console = new_console

    assert formatter._console is new_console
    assert formatter._file is None


@pytest.mark.skipif(
    sys.version_info < (3, 14),
    reason="Argparse didn't support color until Python 3.14",
)
def test_formatter_set_color(mocker: MockerFixture) -> None:
    formatter = ru.Cmd2HelpFormatter(prog="test")

    # return (inside _set_color if sys.version_info < (3, 14))
    mocker.patch("cmd2.argparse_utils.sys.version_info", (3, 13, 0))
    # This should return early without calling super()._set_color
    mock_set_color = mocker.patch("rich_argparse.RichHelpFormatter._set_color")
    formatter._set_color(True)
    mock_set_color.assert_not_called()

    # except TypeError and super()._set_color(color)
    mocker.patch("cmd2.argparse_utils.sys.version_info", (3, 15, 0))

    # Reset mock and make it raise TypeError when called with kwargs
    mock_set_color.reset_mock()

    def side_effect(color: bool, **kwargs: Any) -> None:
        if kwargs:
            raise TypeError("unexpected keyword argument 'file'")
        return

    mock_set_color.side_effect = side_effect

    # This call should trigger the TypeError and then the fallback call
    formatter._set_color(True, file=sys.stdout)

    # It should have been called twice: once with kwargs (failed) and once without (fallback)
    assert mock_set_color.call_count == 2
    mock_set_color.assert_any_call(True, file=sys.stdout)
    mock_set_color.assert_any_call(True)


@pytest.mark.parametrize("line_break", ["\n", "\r\n"])
def test_ansi_decoder_patch(line_break: str) -> None:
    # Check if we are still patching AnsiDecoder.decode(). If this check fails, then Rich
    # has fixed the bug. Therefore, we can remove this test function and ru._AnsiDecoder_decode.
    from rich.ansi import AnsiDecoder

    assert AnsiDecoder.decode is ru._AnsiDecoder_decode

    assert Text.from_ansi("").plain == ""
    assert Text.from_ansi(f"{line_break}").plain == "\n"
    assert Text.from_ansi(f"{line_break}{line_break}").plain == "\n\n"
    assert Text.from_ansi("Hello").plain == "Hello"
    assert Text.from_ansi(f"{line_break}Hello").plain == "\nHello"
    assert Text.from_ansi(f"Hello{line_break}").plain == "Hello\n"
    assert Text.from_ansi(f"Hello{line_break}{line_break}").plain == "Hello\n\n"
    assert Text.from_ansi(f"Hello{line_break}World").plain == "Hello\nWorld"
    assert Text.from_ansi(f"Hello{line_break}{line_break}World").plain == "Hello\n\nWorld"
    assert Text.from_ansi(f"Hello{line_break}World{line_break}").plain == "Hello\nWorld\n"
    assert Text.from_ansi(f"Hello{line_break}World{line_break}{line_break}").plain == "Hello\nWorld\n\n"
    assert Text.from_ansi(f"{line_break}Hello{line_break}World{line_break}{line_break}").plain == "\nHello\nWorld\n\n"

    # Include a mixture of line break types
    assert Text.from_ansi(f"Hello{line_break}\n\r\nWorld").plain == "Hello\n\n\nWorld"
