"""Describe a cmd2 application's commands as plain data, and serve that description over MCP.

This is a placeholder: the finished docstring is written in a later task. The example needs cmd2 4.5.0.
"""

import argparse
import json
import os
import re
from dataclasses import dataclass
from typing import Any

from rich.console import Console

from cmd2 import Cmd2ArgumentParser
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


@dataclass(frozen=True)
class ExclusiveGroup:
    """Arguments of which at most one may be given."""

    arguments: tuple[str, ...]  # the names of the arguments which exclude each other
    required: bool  # one of them must be given


@dataclass(frozen=True)
class Subcommand:
    """One subcommand, as its parent lists it."""

    name: str
    aliases: tuple[str, ...]
    summary: str


@dataclass(frozen=True)
class Description:
    """One command or subcommand, as plain data."""

    path: str  # as typed: "server tag add"
    summary: str
    usage: str
    help: str
    has_parser: bool  # False: the arguments are free-form text
    arguments: tuple[Argument, ...]
    exclusive_groups: tuple[ExclusiveGroup, ...]
    subcommands: tuple[Subcommand, ...]
    subcommand_required: bool
    error: str | None  # why it could not be described; else None


def _format_at_help_width(parser: Cmd2ArgumentParser) -> tuple[str, str]:
    """Return the parser's usage and help as plain text, wrapped at HELP_WIDTH whatever the terminal reports.

    The COLUMNS environment variable overrides the terminal's width, so it is set for the two calls. This is not
    thread safe: call it on the main thread only.
    """
    saved = os.environ.get("COLUMNS")
    os.environ["COLUMNS"] = str(HELP_WIDTH)
    try:
        return plain_text(parser.format_usage()), plain_text(parser.format_help())
    finally:
        if saved is None:
            os.environ.pop("COLUMNS", None)
        else:
            os.environ["COLUMNS"] = saved


def _first_line(value: object) -> str:
    """Return the first non-blank line of a string or a Rich renderable as plain text."""
    for line in plain_text(value).splitlines():
        if line.strip():
            return line.strip()
    return ""


def _is_described(action: argparse.Action) -> bool:
    """Return whether the action is an argument of the command, not the help, the subcommands or a hidden one."""
    if isinstance(action, (argparse._HelpAction, argparse._SubParsersAction)):
        return False
    return action.help != argparse.SUPPRESS


def _describe_subcommands(
    parser: Cmd2ArgumentParser,
) -> tuple[bool, tuple[Subcommand, ...], list[tuple[str, Cmd2ArgumentParser]]]:
    """Return whether a subcommand is required, the subcommands, and each one's primary name with its parser."""
    try:
        action = parser.get_subparsers_action()
    except ValueError:
        return False, (), []
    # argparse has no public way to read the help a subcommand was added with: it keeps one pseudo action per
    # subcommand, named for it, in _choices_actions (cmd2 reads it there too).
    helps = {choice.dest: choice.help for choice in action._choices_actions}
    by_parser: dict[int, list[str]] = {}
    for name, subparser in action.choices.items():
        by_parser.setdefault(id(subparser), []).append(name)
    subcommands: list[Subcommand] = []
    primaries: list[tuple[str, Cmd2ArgumentParser]] = []
    for names in by_parser.values():
        name, *aliases = names  # argparse adds the primary name before its aliases
        subparser = action.choices[name]
        summary = _first_line(helps.get(name)) or _first_line(subparser.description)
        subcommands.append(Subcommand(name=plain_text(name), aliases=tuple(plain_text(a) for a in aliases), summary=summary))
        primaries.append((name, subparser))
    return bool(action.required), tuple(subcommands), primaries


def describe_parser(parser: Cmd2ArgumentParser, path: str, summary: str) -> dict[str, Description]:
    """Describe a parser under its path, and every subcommand under it at every depth under its own path.

    A subcommand's alias is a second key for the same object.
    """
    # argparse has no public way to list a parser's arguments or its mutually exclusive groups.
    actions = [action for action in parser._actions if _is_described(action)]
    described = {id(action): describe_argument(action) for action in actions}
    groups: list[ExclusiveGroup] = []
    for group in parser._mutually_exclusive_groups:  # private, as above
        members = tuple(described[id(a)].name for a in group._group_actions if id(a) in described)
        if len(members) >= 2:
            groups.append(ExclusiveGroup(arguments=members, required=bool(group.required)))
    required, subcommands, children = _describe_subcommands(parser)
    usage, help_text = _format_at_help_width(parser)
    result = {
        path: Description(
            path=path,
            summary=summary,
            usage=usage,
            help=help_text,
            has_parser=True,
            arguments=tuple(described.values()),
            exclusive_groups=tuple(groups),
            subcommands=subcommands,
            subcommand_required=required,
            error=None,
        )
    }
    for (name, subparser), subcommand in zip(children, subcommands, strict=True):
        child_path = f"{path} {name}"
        found = describe_parser(subparser, child_path, subcommand.summary)
        result.update(found)
        for alias in subcommand.aliases:
            result[f"{path} {alias}"] = found[child_path]
    return result
