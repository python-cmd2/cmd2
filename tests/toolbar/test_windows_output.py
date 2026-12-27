"""Tests for writing to a Windows console without its rows ceasing to wrap in between.

The console here is an imitation, on every platform. It has the one behavior which matters: Windows Terminal
forgets that a row is full as soon as wrapping is turned off, and writes the next character over the last one.
"""

import ctypes
import io
from types import SimpleNamespace
from typing import Any

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from cmd2.toolbar.terminal_display import PhysicalTerminal
from cmd2.toolbar.windows_output import WrappingOutput, keep_wrapping

PROCESSED, WRAP, ESCAPES = 1, 2, 4
HANDLE = 1234


class Console(io.StringIO):
    """A Windows console of 10 columns with its API, and the stream which writes to it."""

    def __init__(self, mode: int = PROCESSED | WRAP | ESCAPES) -> None:
        super().__init__()
        self.mode = mode
        self.modes_of_writes: list[int] = []
        self.rows = [""]
        self.row_is_full = False
        self.exists = True
        self.fails = False
        # The parts of the API which are used
        self.GetStdHandle = self.get_handle
        self.GetConsoleMode = self.get_mode
        self.SetConsoleMode = self.set_mode

    def get_handle(self, number: int) -> int:
        assert number == -11
        return HANDLE

    def get_mode(self, handle: Any, mode: Any) -> int:
        assert handle.value == HANDLE
        if self.exists:
            mode.contents.value = self.mode
        return int(self.exists)

    def set_mode(self, handle: Any, mode: int) -> int:
        assert handle.value == HANDLE
        self.mode = mode
        if not mode & WRAP:
            self.row_is_full = False
        return 1

    def write(self, text: str) -> int:
        self.modes_of_writes.append(self.mode)
        if self.fails:
            raise OSError("the console is gone")
        for char in text:
            if self.row_is_full:
                self.rows.append("")
            self.rows[-1] = self.rows[-1][:9] + char
            self.row_is_full = len(self.rows[-1]) == 10 and bool(self.mode & WRAP)
        return len(text)


class WindowsOutput(DummyOutput):
    """prompt-toolkit's output for such a console, whose flush turns wrapping off for as long as it takes."""

    def __init__(self, console: Console) -> None:
        self.console = console
        self.vt100_output = Vt100_Output(console, lambda: Size(24, 9))
        self.flushes = 0

    def write_raw(self, data: str) -> None:
        self.vt100_output.write_raw(data)

    def get_win32_screen_buffer_info(self) -> SimpleNamespace:
        return SimpleNamespace(dwSize=SimpleNamespace(X=10, Y=24))

    def flush(self) -> None:
        self.flushes += 1
        mode, self.console.mode = self.console.mode, PROCESSED | ESCAPES
        self.console.row_is_full = False
        try:
            self.vt100_output.flush()
        finally:
            self.console.mode = mode


def write(output: Any, *pieces: str) -> None:
    for piece in pieces:
        output.write_raw(piece)
        output.flush()


def test_a_row_which_is_full_is_not_forgotten_between_two_writes() -> None:
    console = Console()
    backend = WindowsOutput(console)
    write(backend, "0123456789", "ab")
    assert console.rows == ["012345678b"], "the console does not behave as Windows Terminal does"

    console = Console()
    write(WrappingOutput(WindowsOutput(console), console), "0123456789", "ab")  # type: ignore[arg-type]
    assert console.rows == ["0123456789", "ab"]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("mode", [PROCESSED | WRAP, PROCESSED | WRAP | ESCAPES, WRAP | 8, 0])
def test_the_console_has_its_own_mode_back_after_each_flush(mode, fails) -> None:
    """Escape sequences are processed and rows wrap while it is written to, and any other setting is left as it is."""
    console = Console(mode)
    output = WrappingOutput(WindowsOutput(console), console)  # type: ignore[arg-type]
    console.fails = fails
    output.write_raw("text")
    if fails:
        with pytest.raises(OSError, match="the console is gone"):
            output.flush()
    else:
        output.flush()
    assert console.modes_of_writes == [mode | PROCESSED | WRAP | ESCAPES]
    assert console.mode == mode


def test_output_which_goes_to_no_console_is_flushed_as_ever() -> None:
    console = Console()
    console.exists = False
    backend = WindowsOutput(console)
    write(WrappingOutput(backend, console), "text")  # type: ignore[arg-type]
    assert backend.flushes == 1
    assert console.rows == ["text"]


def test_nothing_but_the_flush_is_different() -> None:
    backend = WindowsOutput(Console())
    output = WrappingOutput(backend, backend.console)  # type: ignore[arg-type]
    assert output.vt100_output is backend.vt100_output
    assert output.get_win32_screen_buffer_info().dwSize.X == 10


def test_only_an_output_for_a_windows_console_is_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    console = Console()
    backend = WindowsOutput(console)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=console), raising=False)
    terminal = Vt100_Output(io.StringIO(), lambda: Size(24, 80))
    assert keep_wrapping(terminal) is terminal
    write(keep_wrapping(backend), "0123456789", "ab")
    assert console.rows == ["0123456789", "ab"]
    monkeypatch.delattr(ctypes, "windll")
    assert keep_wrapping(backend) is backend


def test_the_toolbar_and_command_output_are_written_through_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows are still reserved by what the output is, and it is the application's own output still."""
    console = Console()
    backend = WindowsOutput(console)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=console), raising=False)
    terminal = PhysicalTerminal(backend)
    assert isinstance(terminal.output, WrappingOutput)
    assert terminal.backend is backend
    assert terminal.backend_name.endswith(".WindowsOutput")
