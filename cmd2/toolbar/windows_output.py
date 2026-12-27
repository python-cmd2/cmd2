"""Write to a Windows console without its rows ceasing to wrap in between.

A terminal does not start another row as soon as one is full. It waits for the next character, and
remembers until then that the row is full. prompt-toolkit's output for Windows gives the console a mode
for each flush in which rows do not wrap, and its own mode back afterwards. Windows Terminal forgets
that a row is full when it is told not to wrap, so the next character would be written over the last one.

What is written here keeps wrapping turned on throughout. prompt-toolkit's renderer and the toolbar turn
it off for themselves, by an escape sequence, while they draw.
"""

import ctypes
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:  # pragma: no cover
    from prompt_toolkit.output import Output

_STD_OUTPUT_HANDLE = -11

#: What a console has to do with what is written to it: process control characters, wrap its rows, and
#: process escape sequences
_MODE_FOR_WRITING = 0x0001 | 0x0002 | 0x0004


class WrappingOutput:
    """An output for a Windows console, whose own flush is the one thing done differently.

    Everything else is the output's, as prompt-toolkit's own class for such a console takes most of what
    it does from the two outputs it is made of.
    """

    def __init__(self, output: "Output", kernel32: Any) -> None:
        """Write through an output.

        :param output: prompt-toolkit's output for the console
        :param kernel32: the Windows API
        """
        self._output = output
        self._kernel32 = kernel32

    def flush(self) -> None:
        """Write what the output has kept until now, with the console in a mode in which its rows wrap."""
        handle = ctypes.c_void_p(self._kernel32.GetStdHandle(_STD_OUTPUT_HANDLE))
        mode = ctypes.c_ulong()
        if not self._kernel32.GetConsoleMode(handle, ctypes.pointer(mode)):
            # There is no console, and so no mode to keep
            self._output.flush()
            return
        self._kernel32.SetConsoleMode(handle, mode.value | _MODE_FOR_WRITING)
        try:
            self.vt100_output.flush()
        finally:
            self._kernel32.SetConsoleMode(handle, mode.value)

    def __getattr__(self, name: str) -> Any:
        """Take everything else from the output."""
        return getattr(self._output, name)


def keep_wrapping(output: "Output") -> "Output":
    """Have an output not turn off wrapping as it is flushed, which only one for a Windows console does.

    :param output: the output prompt-toolkit selected
    :return: what to write through instead, or the output itself where it is no such one
    """
    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(output, "vt100_output"):
        return output
    return cast("Output", WrappingOutput(output, windll.kernel32))
