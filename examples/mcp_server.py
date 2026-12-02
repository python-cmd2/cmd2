"""Describe a cmd2 application's commands as plain data, and serve that description over MCP.

This is a placeholder: the finished docstring is written in a later task. The example needs cmd2 4.5.0.
"""

import argparse
import json
import re
from dataclasses import dataclass
from typing import Any

from rich.console import Console

from cmd2.constants import INFINITY

# ---------------------------------------------------------------------------------------------------------------------
# Part 1: Describing
#
# Turn a command's parser into plain data: frozen dataclasses which hold tuples, strings, numbers and nothing else.
# ---------------------------------------------------------------------------------------------------------------------

# Help text is wrapped at this many columns, whatever the size of the terminal.
HELP_WIDTH = 100

# Each sequence has a 7-bit form (ESC followed by a character) and an 8-bit form (one C1 character: CSI is \x9b, OSC is \x9d).
# An OSC sequence (a hyperlink is one) ends with BEL, with ST (ESC followed by a backslash, or \x9c).
_OSC_SEQUENCE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x9c|\x1b\\)")
_CSI_SEQUENCE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
# Every control character (Unicode category Cc, which includes C1) except a tab (\x09) and a newline (\x0a).
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def plain_text(value: object) -> str:
    """Return a string, a Rich renderable or None as text with no escape sequence.

    The result holds no control character other than a newline or a tab. None is "".
    """
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        console = Console(force_terminal=False, color_system=None, width=HELP_WIDTH)
        with console.capture() as capture:
            console.print(value)
        text = capture.get()
    # cmd2.string_utils.strip_style() is not enough here: it leaves hyperlinks.
    text = _OSC_SEQUENCE.sub("", text)
    text = _CSI_SEQUENCE.sub("", text)
    return _CONTROL_CHARACTERS.sub("", text)


@dataclass(frozen=True)
class Argument:
    """One argument of a command, as plain data."""

    name: str  # the destination
    metavar: str | None  # where one is set; a tuple metavar joined with spaces
    flags: tuple[str, ...]  # ("-n", "--lines"); () for a positional
    help: str
    required: bool
    min_values: int
    max_values: int | None  # None when unbounded
    takes_rest_of_line: bool  # nargs=argparse.REMAINDER
    default: Any  # None when there is none worth stating
    choices: tuple[str, ...] | None  # None unless choices= was given
    dynamic_choices: bool  # a choices_provider or a completer; never called
    type: str | None
    repeatable: bool  # append, append_const, count, extend


# The same four action classes which cmd2's tab completion treats as repeatable.
_REPEATABLE_ACTIONS = (
    argparse._AppendAction,
    argparse._AppendConstAction,
    argparse._CountAction,
    argparse._ExtendAction,
)


def _value_range(action: argparse.Action) -> tuple[int, int | None]:
    """Return the fewest and the most values an argument takes, with None for no most."""
    nargs_range = action.get_nargs_range()
    if nargs_range is not None:
        low, high = nargs_range
        return int(low), None if high == INFINITY else int(high)
    nargs = action.nargs
    if nargs is None:
        # Flags such as store_true have nargs=0 and take none, which is not the same as one.
        return 1, 1
    if nargs == argparse.OPTIONAL:
        return 0, 1
    if nargs in (argparse.ZERO_OR_MORE, argparse.REMAINDER):
        return 0, None
    if nargs == argparse.ONE_OR_MORE:
        return 1, None
    return int(nargs), int(nargs)


def _plain_data(value: Any) -> Any:
    """Return plain data like the value, with every string (a dict's keys too) through plain_text()."""
    if isinstance(value, str):
        return plain_text(value)
    if isinstance(value, list):
        return [_plain_data(item) for item in value]
    if isinstance(value, dict):
        return {plain_text(key): _plain_data(item) for key, item in value.items()}
    return value


def _describe_default(action: argparse.Action) -> Any:
    """Return the default as data which JSON can hold: a copy, never the parser's own object."""
    default = action.default
    if default is None or default == argparse.SUPPRESS:
        return None
    try:
        # A round trip makes a copy of plain data, so a later change to the application's list does not reach it.
        return _plain_data(json.loads(json.dumps(default)))
    except (TypeError, ValueError):
        return plain_text(repr(default))


def _describe_type(action: argparse.Action) -> str | None:
    """Return the name of the argument's type callable, or its repr when it has no name."""
    if action.type is None:
        return None
    return plain_text(getattr(action.type, "__name__", None) or repr(action.type))


def describe_argument(action: argparse.Action) -> Argument:
    """Describe one argument of a parser, without calling a choices provider or a completer."""
    low, high = _value_range(action)
    is_option = bool(action.option_strings)
    metavar = action.metavar
    if isinstance(metavar, tuple):
        metavar = " ".join(metavar)
    help_text = action.help if isinstance(action.help, str) and action.help != argparse.SUPPRESS else ""
    return Argument(
        name=action.dest,
        metavar=None if metavar is None else plain_text(metavar),
        flags=tuple(plain_text(flag) for flag in action.option_strings),
        help=plain_text(help_text),
        required=bool(action.required) if is_option else low >= 1,
        min_values=low,
        max_values=high,
        takes_rest_of_line=action.nargs == argparse.REMAINDER,
        default=_describe_default(action),
        choices=None if action.choices is None else tuple(plain_text(str(choice)) for choice in action.choices),
        dynamic_choices=action.get_choices_provider() is not None or action.get_completer() is not None,
        type=_describe_type(action),
        repeatable=isinstance(action, _REPEATABLE_ACTIONS),
    )
