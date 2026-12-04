"""Describe a cmd2 application's commands as plain data, and serve that description over MCP.

A cmd2 application which, while its prompt is live, serves a read-only description of its own commands to an AI
assistant over MCP (the Model Context Protocol). The server never runs a command: it tells the assistant which commands
exist, what arguments each takes, and which shortcuts, aliases and macros there are. The assistant works out the command
line, and the person types it at the prompt.

The example is in three parts: describing a cmd2 application's commands as plain data, serving that description from a
worker thread (McpServerMixin, which can be copied into another application), and a pretend "fleet console" which gives
the describing code every kind of command to describe.

It needs cmd2 4.5.0 or later, and the MCP SDK (version 2 or later), which is not a dependency of cmd2. From a checkout
of the cmd2 repository::

    uv run --group examples examples/mcp_server.py

The server listens on http://127.0.0.1:8765/mcp, and the intro printed at the start says so. Always use 127.0.0.1 and
not localhost: the server listens on the IPv4 address only. The switches are::

    --mcp-port PORT    serve on this port (0 lets the system choose one)
    --no-mcp           run without a server, and without the SDK

At the prompt, "mcp status" says whether there is a server, and how recent its description is. A client which is
connected can call three tools: list_commands, describe_command and list_shortcuts_aliases_macros. To connect Claude
Code to the server, and check that it is connected::

    claude mcp add --transport http fleet http://127.0.0.1:8765/mcp
    claude mcp list

The MCP Inspector can list the tools. Its version 2 takes the server's address as an argument::

    npx @modelcontextprotocol/inspector@latest --cli http://127.0.0.1:8765/mcp --method tools/list

Things to try with an assistant which is connected, and the command lines each should lead to::

    "Deploy version 2.1.0 of the api service to staging, without changing anything."
        deploy api --version 2.1.0 --env staging --dry-run
    "Add the tags web and eu to the server web-2."
        server tag add web-2 web eu
    "Back up the site service." The backup command exists only once its plugin is loaded:
        plugin load backups
        backup site

The page which documents the example: https://cmd2.readthedocs.io/en/latest/examples/mcp_server/
"""

import argparse
import contextlib
import copy
import importlib
import inspect
import itertools
import json
import logging
import re
import signal
import socket
import sys
import threading
import time
from collections import deque
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache, partial
from types import FrameType
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar

from rich.console import Console, RenderableType

import cmd2
from cmd2 import Choices, Cmd, Cmd2ArgumentParser
from cmd2.constants import INFINITY, MULTILINE_TERMINATOR
from cmd2.exceptions import Cmd2ShlexError
from cmd2.parsing import StatementParser, shlex_split
from cmd2.rich_utils import HelpFormatterRenderable
from cmd2.utils import strip_doc_annotations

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
    # A filesystem string may contain surrogate-escaped bytes. Preserve them visibly in UTF-8 JSON.
    return _CONTROL_CHARACTERS.sub("", text).encode("utf-8", "backslashreplace").decode("utf-8")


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
    takes_rest_of_line: bool  # nargs=argparse.REMAINDER, or argparse.PARSER, which takes one value first
    parser_default: Any  # declared on the action; a namespace provider can supply a different value
    choices: tuple[str, ...] | None  # None unless choices= was given; no more than MAX_CHOICES of them
    more_choices: bool  # choices which are not listed: past the first MAX_CHOICES, or all of them, which are an iterator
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
    if nargs in (argparse.ONE_OR_MORE, argparse.PARSER):  # PARSER: one value, then the rest of the line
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
    if default is None or default is argparse.SUPPRESS:
        return None
    try:
        # A round trip makes a copy of plain data, so a later change to the application's list does not reach it. NaN and
        # an infinity, anywhere in the default, are refused: the SDK would send each as JSON null, which says there is no
        # default. Such a default is described by its repr(), as a whole.
        return _plain_data(json.loads(json.dumps(default, allow_nan=False)))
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
    choices, more_choices = _listed_choices(action.choices)
    is_option = bool(action.option_strings)
    metavar = action.metavar
    if isinstance(metavar, tuple):
        metavar = " ".join(metavar)
    help_text = action.help if isinstance(action.help, str) and action.help != argparse.SUPPRESS else ""
    return Argument(
        name=plain_text(action.dest),
        metavar=None if metavar is None else plain_text(metavar),
        flags=tuple(plain_text(flag) for flag in action.option_strings),
        help=plain_text(help_text),
        required=bool(action.required) if is_option else low >= 1,
        min_values=low,
        max_values=high,
        takes_rest_of_line=action.nargs in (argparse.REMAINDER, argparse.PARSER),
        parser_default=_describe_default(action),
        choices=choices,
        more_choices=more_choices,
        dynamic_choices=action.get_choices_provider() is not None or action.get_completer() is not None,
        type=_describe_type(action),
        repeatable=isinstance(action, _REPEATABLE_ACTIONS),
    )


# The most of an argument's choices which are listed. argparse checks a value against range(2**32) at once, but listing
# all of it would take minutes and gigabytes, on the main thread, before the first prompt.
MAX_CHOICES = 1000


def _listed_choices(choices: Any) -> tuple[tuple[str, ...] | None, bool]:
    """Return the first MAX_CHOICES of an argument's choices as plain text, or None for none, and whether there are more.

    No more of them are read than that. Choices which are an iterator are not listed at all: listing them would use up
    what argparse checks each value against.
    """
    if choices is None:
        return None, False
    if isinstance(choices, Iterator):
        return None, True
    first = list(itertools.islice(choices, MAX_CHOICES + 1))
    return tuple(plain_text(str(choice)) for choice in first[:MAX_CHOICES]), len(first) > MAX_CHOICES


@dataclass(frozen=True)
class ExclusiveGroup:
    """Arguments of which at most one may be given. A required group may have one: the others are hidden."""

    # The arguments which exclude each other: an option by its first flag ("--follow"), a positional by its name. Two
    # options may share a destination, and so a name, but never a flag.
    arguments: tuple[str, ...]
    required: bool  # one of them must be given


@dataclass(frozen=True)
class Subcommand:
    """One subcommand, as its parent lists it."""

    name: str
    typed: str  # append this spelling to the parent path for describe_command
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


@dataclass(frozen=True)
class _ShownSubcommand:
    """A subcommand as its parent's description shows it: by those of its names which can be typed."""

    names: tuple[str, ...]  # all of them, as argparse has them, the primary first
    shown: tuple[str, ...]  # those which can be typed, in the same order: the first stands for the subcommand
    needs_separator: bool  # the parent must consume -- before this name
    parser: Cmd2ArgumentParser
    subcommand: Subcommand


def _shown_subcommands(parser: Cmd2ArgumentParser, shown: Sequence[_ShownSubcommand]) -> dict[int, argparse.Action]:
    """Return a copy of the parser's subcommands action which knows only the subcommands shown, by the names shown.

    It is returned under the id of the action, or nothing is where argparse would show the subcommands so already.
    """
    try:
        action = parser.get_subparsers_action()
    except ValueError:
        return {}
    if [name for each in shown for name in each.shown] == list(action.choices):
        return {}
    # As in _describe_subcommands(), each subcommand added with help= has a pseudo action, named for it, here.
    pseudo = {choice.dest: choice for choice in action._choices_actions}
    shown_action = copy.copy(action)
    shown_action.choices = {name: each.parser for each in shown for name in each.shown}
    shown_action._choices_actions = []
    for each in shown:
        choice = pseudo.get(each.names[0])
        if choice is None:
            continue  # one added without help= has no line in help
        if each.shown != each.names:
            # One as add_parser() makes it: named for the subcommand, with its aliases after the name in help.
            choice = argparse._SubParsersAction._ChoicesPseudoAction(each.shown[0], each.shown[1:], choice.help)
        shown_action._choices_actions.append(choice)
    return {id(action): shown_action}


def _to_render(
    parser: Cmd2ArgumentParser, shown: Sequence[_ShownSubcommand], omitted: Sequence[argparse.Action]
) -> Cmd2ArgumentParser:
    """Return a display copy whose usage and help name only the subcommands shown, by the names shown.

    argparse would list every subcommand by every name: usage among the choices, and help with ==SUPPRESS== for the help
    of a hidden one. It would also read all of an argument's choices, to list them or to expand %(choices)s in a help,
    which uses up choices which are an iterator, though argparse reads them again to check each value given, and could
    take minutes for range(2**32). Render those arguments with a marker for the omitted choices.

    The parser itself is never changed. The copy is shallow: its lists of actions and of groups are its own, and name a
    copy of each action which is rendered differently.
    """
    replaced = _shown_subcommands(parser, shown)
    for action in omitted:
        unlisted = replaced[id(action)] = copy.copy(action)
        unlisted.choices = ("(choices omitted)",)
        if unlisted.metavar is None:
            # Keep the usual metavar in usage. The marker belongs in help that asks for %(choices)s.
            formatter = parser._get_formatter()
            if action.option_strings:
                unlisted.metavar = formatter._get_default_metavar_for_optional(action)
            else:
                unlisted.metavar = formatter._get_default_metavar_for_positional(action)
    rendered = copy.copy(parser)
    rendered.formatter_class = partial(_snapshot_formatter, parser)
    if not replaced:
        return rendered
    rendered._actions = [replaced.get(id(each), each) for each in parser._actions]
    rendered._action_groups = _with_replaced(parser._action_groups, replaced)
    rendered._mutually_exclusive_groups = _with_replaced(parser._mutually_exclusive_groups, replaced)
    return rendered


_Group = TypeVar("_Group", bound=argparse._ArgumentGroup)


def _with_replaced(groups: list[_Group], replaced: Mapping[int, argparse.Action]) -> list[_Group]:
    """Return the groups, with a copy in place of each which holds an action replaced, holding its replacement."""
    result = []
    for group in groups:
        if any(id(each) in replaced for each in group._group_actions):
            own = copy.copy(group)
            own._group_actions = [replaced.get(id(each), each) for each in group._group_actions]
            result.append(own)
        else:
            result.append(group)
    return result


def _snapshot_formatter(parser: Cmd2ArgumentParser, prog: str, **kwargs: Any) -> cmd2.Cmd2HelpFormatter:
    """Build the configured formatter and render at a fixed width without changing the prompt or process environment."""
    factory = parser.formatter_class
    if "width" in inspect.signature(factory).parameters:
        kwargs["width"] = HELP_WIDTH
    formatter = factory(prog=prog, **kwargs)
    formatter._width = HELP_WIDTH  # also supports custom formatters which take only prog and file
    formatter.console = copy.copy(formatter.console)
    formatter.console.width = HELP_WIDTH
    return formatter


def _first_line(value: object) -> str:
    """Return the first non-blank line of a string or a Rich renderable as plain text."""
    for line in plain_text(value).splitlines():
        if line.strip():
            return line.strip()
    return ""


def _parser_summary(parser: Cmd2ArgumentParser) -> str:
    """Return the first line of the description as text, using the parser's formatter when required."""
    if isinstance(parser.description, HelpFormatterRenderable):
        formatter = _snapshot_formatter(parser, parser.prog)
        formatter.add_text(parser.description)
        return _first_line(formatter.format_help())
    return _first_line(parser.description)


def _is_described(action: argparse.Action) -> bool:
    """Return whether the action is an argument of the command, not the help, the subcommands or a hidden one."""
    if isinstance(action, (argparse._HelpAction, argparse._SubParsersAction)):
        return False
    return action.help != argparse.SUPPRESS


def _exclusive_name(argument: Argument) -> str:
    """Name an argument as an exclusive group does: an option by its first flag, a positional by its name."""
    return argument.flags[0] if argument.flags else argument.name


@dataclass(frozen=True)
class _Reading:
    """How the prompt reads the words typed after a command's name, and gives them to its parser."""

    statements: StatementParser  # with the application's terminators, which is all that such a word depends on
    keeps_quotes: bool  # the command's preserve_quotes: argparse is given each word with its quotation marks

    def argument_for(self, word: str) -> str | None:
        """The argument which argparse is given for a word typed after the command, or None where it is not one whole.

        The prompt splits a word where it is not quoted at whitespace, a redirection character or a terminator. It
        takes off the quotation marks around the word, not those inside it, unless the command keeps them.
        """
        try:
            statement = self.statements.parse(f"command {word}")
        except Cmd2ShlexError:  # a quotation which is never closed
            return None
        if statement.args != word or len(statement.argv) != 2:
            return None
        return statement.arg_list[0] if self.keeps_quotes else statement.argv[1]

    def as_typed(self, name: str) -> str | None:
        """A subcommand's name as it is typed at the prompt, or None where the prompt cannot take it whole.

        It is typed as it is where the prompt takes it so, and otherwise quoted. A name with both quotation marks in
        it and, say, a space cannot be typed at all, nor can a name with a space if the command keeps its quotes.
        """
        return next((typed for typed in (name, f'"{name}"', f"'{name}'") if self.argument_for(typed) == name), None)


class _NotASubcommandError(Exception):
    """Raised in place of argparse's error() by the copy of a parser which _needs_end_of_options() asks."""


def _refuse(message: str) -> NoReturn:
    raise _NotASubcommandError(message)


def _needs_end_of_options(parser: Cmd2ArgumentParser, name: str) -> bool:
    """Whether argparse would treat this word as option syntax before the end-of-options marker."""
    if name == "--":
        return True
    # Python 3.11 reports an ambiguous abbreviation with error(), which would print and exit.
    asked = copy.copy(parser)
    asked.error = _refuse  # the copy's own: the parser which the prompt uses is never changed
    try:
        return asked._parse_optional(name) is not None
    except _NotASubcommandError:
        return True


@cache
def _subparser_consumes_separator() -> bool:
    """Whether this argparse strips a leading -- from a subparser action. The fix was backported."""
    probe = argparse.ArgumentParser(prog="probe", add_help=False, exit_on_error=False)
    probe.add_subparsers(dest="child", required=True).add_parser("-x")
    try:
        return probe.parse_args(["--", "-x"]).child == "-x"
    except argparse.ArgumentError:
        return False


def _preceding_positionals(parser: Cmd2ArgumentParser) -> list[argparse.Action]:
    """Positionals that argparse assigns before handing the remaining words to a child parser."""
    preceding = itertools.takewhile(lambda action: not isinstance(action, argparse._SubParsersAction), parser._actions)
    return [action for action in preceding if not action.option_strings]


def _reserved_positionals(rendered: Cmd2ArgumentParser) -> list[argparse.Action]:
    """Render trailing parent positionals at their minimum arity. The subparser consumes all additional words."""
    subparsers_index = next(i for i, action in enumerate(rendered._actions) if isinstance(action, argparse._SubParsersAction))
    reserved = []
    for action in rendered._actions[subparsers_index + 1 :]:
        if action.option_strings or action.help is argparse.SUPPRESS:
            continue
        minimum, maximum = _value_range(action)
        if minimum == 0:
            continue
        if minimum == maximum:
            reserved.append(action)
            continue
        display = copy.copy(action)
        display.nargs = minimum
        display.set_nargs_range(None)
        if isinstance(display.metavar, tuple):
            display.metavar = display.metavar[:minimum]
        reserved.append(display)
    return reserved


def _describe_subcommands(
    parser: Cmd2ArgumentParser, reading: _Reading, file_prefixes: str
) -> tuple[bool, list[_ShownSubcommand]]:
    """Return whether a subcommand is required, and each subcommand as its parent's description shows it.

    Subcommands added with add_subparsers(help=argparse.SUPPRESS) are all left out, since help and usage leave all of them
    out. A subcommand added with help=argparse.SUPPRESS is left out, since help leaves it out of its list. So is one which
    cannot be typed by any of its names, since no path to it could be typed. A name can be typed where it is served as
    it is, without what plain_text() takes out of it, the prompt takes it whole, and argparse takes it for the name of
    a subcommand, not an option. Of the others, a name which cannot be typed is left out; where that is the primary
    name, the first alias which can be typed stands for the subcommand.
    """
    try:
        action = parser.get_subparsers_action()
    except ValueError:
        return False, []
    if action.help == argparse.SUPPRESS:
        return bool(action.required), []
    # argparse has no public way to read the help a subcommand was added with: it keeps one pseudo action per
    # subcommand, named for it, in _choices_actions (cmd2 reads it there too).
    helps = {choice.dest: choice.help for choice in action._choices_actions}
    by_parser: dict[int, list[str]] = {}
    for name, subparser in action.choices.items():
        by_parser.setdefault(id(subparser), []).append(name)
    prefixes = tuple(file_prefixes + (parser.fromfile_prefix_chars or ""))
    can_end_options = "-" not in prefixes and (bool(_preceding_positionals(parser)) or _subparser_consumes_separator())
    shown: list[_ShownSubcommand] = []
    for names in by_parser.values():
        help_text = helps.get(names[0])  # argparse adds the primary name before its aliases
        if isinstance(help_text, str) and help_text == argparse.SUPPRESS:
            continue  # with its aliases, as a hidden command is left out
        typable = []
        for name in names:
            if plain_text(name) != name or name.startswith(prefixes):
                continue  # it would be served as a different name, or expanded as a file before option parsing
            typed = reading.as_typed(name)
            if typed is None:
                continue
            needs_separator = _needs_end_of_options(parser, name)
            if not needs_separator or can_end_options:
                typable.append((name, typed, needs_separator))
        if not typable:
            continue
        subparser = action.choices[names[0]]
        summary = _first_line(help_text) or _parser_summary(subparser)
        (first, typed, needs_separator), *others = typable
        subcommand = Subcommand(name=first, typed=typed, aliases=tuple(name for name, _, _ in others), summary=summary)
        shown.append(
            _ShownSubcommand(
                names=tuple(names),
                shown=tuple(name for name, _, _ in typable),
                needs_separator=needs_separator,
                parser=subparser,
                subcommand=subcommand,
            )
        )
    return bool(action.required), shown


def _child_prog_prefix(rendered: Cmd2ArgumentParser) -> str:
    """Show the parent arguments needed before the child, using their display actions."""
    if rendered._custom_subparsers_prog:
        return rendered.get_subparsers_action()._prog_prefix
    groups = rendered._mutually_exclusive_groups
    group_members = {id(action) for group in groups if group.required for action in group._group_actions}
    required = [a for a in rendered._actions if a.option_strings and (a.required or id(a) in group_members)]
    preceding = _preceding_positionals(rendered)
    if not required and not preceding:
        return rendered.prog
    prog = rendered.prog
    rendering = prog if _TAB_STAND_IN in prog else prog.replace("\t", _TAB_STAND_IN)
    formatter = rendered.formatter_class(prog=rendering)
    formatter.add_usage(None, [*required, *preceding], groups, prefix="")
    usage = plain_text(formatter.format_help()).strip()
    return usage if rendering == prog else usage.replace(_TAB_STAND_IN, "\t")


# A noncharacter: Unicode keeps these for a program's own use, out of text written for people, such as help.
_TAB_STAND_IN = "\ufdd0"


def _usage_and_help(rendered: Cmd2ArgumentParser) -> tuple[str, str]:
    """Render the display parser, preserving tabs in quoted command paths."""
    prog = rendered.prog
    rendering = prog if _TAB_STAND_IN in prog else prog.replace("\t", _TAB_STAND_IN)
    if rendering != prog:
        rendered = copy.copy(rendered)
        rendered.prog = rendering
    usage = plain_text(rendered.format_usage()).rstrip()
    help_text = plain_text(rendered.format_help()).rstrip()
    if rendering == prog:
        return usage, help_text
    return usage.replace(_TAB_STAND_IN, "\t"), help_text.replace(_TAB_STAND_IN, "\t")


def describe_parser(
    parser: Cmd2ArgumentParser,
    path: str,
    summary: str,
    terminators: Collection[str] = (MULTILINE_TERMINATOR,),
    *,
    keeps_quotes: bool = False,
) -> dict[str, Description]:
    """Describe a parser under its path, and every subcommand under it at every depth under its own path.

    A subcommand is there once, under its path as it is typed: its parent's, then its name, as it is where the prompt
    takes it whole and otherwise quoted, which the application's terminators and the command's preserve_quotes
    (keeps_quotes) help decide. Its usage and help name it
    the same way. A name which the prompt cannot take whole has no path which can be typed, and is left out wherever
    it would be named, as a hidden subcommand is: an alias which can be typed stands for a subcommand whose name
    cannot. answer_describe_command() finds one by an alias through its parent.

    The usage and help of the parser itself name it by its path, whatever its prog: cmd2 gives a command which is
    another's function under a second name, as do_orate = do_speak makes it, the other's parser, prog and all.
    """
    reading = _Reading(StatementParser(terminators=terminators), keeps_quotes)
    return _describe_parser_as(parser, path, summary, reading, path, "")


def _describe_parser_as(
    parser: Cmd2ArgumentParser,
    path: str,
    summary: str,
    reading: _Reading,
    prog: str,
    file_prefixes: str,
    trailing: Sequence[argparse.Action] = (),
    trailing_groups: Sequence[argparse._MutuallyExclusiveGroup] = (),
) -> dict[str, Description]:
    """describe_parser(), for a parser whose prog is rendered as the one given, under parsers with those file prefixes."""
    # argparse has no public way to list a parser's arguments or its mutually exclusive groups.
    actions = [action for action in parser._actions if _is_described(action)]
    described = {id(action): describe_argument(action) for action in actions}
    groups: list[ExclusiveGroup] = []
    for group in parser._mutually_exclusive_groups:  # private, as above
        members = tuple(_exclusive_name(described[id(a)]) for a in group._group_actions if id(a) in described)
        # A required group whose other members are hidden still requires its one visible member, as argparse does.
        if len(members) >= 2 or (group.required and members):
            groups.append(ExclusiveGroup(arguments=members, required=bool(group.required)))
    required, shown = _describe_subcommands(parser, reading, file_prefixes)
    omitted = [action for action in actions if described[id(action)].more_choices]
    rendered = _to_render(parser, shown, omitted)
    rendered.prog = prog
    if trailing:
        # argparse reserves these words for the parent after the child has parsed its own arguments.
        # Include them in usage, but keep the child's argument help and the live parser untouched.
        rendered._actions = [*rendered._actions, *trailing]
        rendered._mutually_exclusive_groups = [*rendered._mutually_exclusive_groups, *trailing_groups]
        if rendered.usage is not None and rendered.usage is not argparse.SUPPRESS:
            formatter = rendered.formatter_class(prog="")
            formatter.add_usage(None, trailing, trailing_groups, prefix="")
            suffix = plain_text(formatter.format_help()).strip().replace("%", "%%")
            rendered.usage = f"{rendered.usage} {suffix}".rstrip()
    usage, help_text = _usage_and_help(rendered)
    result = {
        path: Description(
            path=path,
            summary=summary,
            usage=usage,
            help=help_text,
            has_parser=True,
            arguments=tuple(described.values()),
            exclusive_groups=tuple(groups),
            subcommands=tuple(each.subcommand for each in shown),
            subcommand_required=required,
            error=None,
        )
    }
    if not shown:
        return result
    prefix = _child_prog_prefix(rendered)
    child_trailing = _reserved_positionals(rendered)
    child_groups = [g for g in rendered._mutually_exclusive_groups if all(a in child_trailing for a in g._group_actions)]
    original_prefix = parser.get_subparsers_action()._prog_prefix
    inner_prefixes = file_prefixes + (parser.fromfile_prefix_chars or "")
    for each in shown:
        typed = each.subcommand.typed
        child_prog = each.parser.prog
        if child_prog == f"{original_prefix} {each.names[0]}":
            separator = " -- " if each.needs_separator else " "
            child_prog = f"{prefix}{separator}{typed}"
        child_path = f"{path} {typed}"
        result.update(
            _describe_parser_as(
                each.parser,
                child_path,
                each.subcommand.summary,
                reading,
                child_prog,
                inner_prefixes,
                child_trailing,
                child_groups,
            )
        )
    return result


@dataclass(frozen=True)
class Command:
    """One command, as the list of commands shows it."""

    name: str
    category: str
    summary: str
    has_parser: bool
    subcommands: tuple[str, ...]  # the typed spellings of its first level of subcommands
    error: str | None


@dataclass(frozen=True)
class Category:
    """The commands of one help category."""

    name: str
    commands: tuple[Command, ...]


@dataclass(frozen=True)
class Shortcut:
    """A shortcut, such as "?" for "help"."""

    shortcut: str
    command: str


@dataclass(frozen=True)
class Alias:
    """An alias and what it stands for."""

    name: str
    value: str


@dataclass(frozen=True)
class Macro:
    """A macro and what it stands for."""

    name: str
    value: str
    minimum_arg_count: int


@dataclass(frozen=True)
class TypingRules:
    """The rules which decide how a line of input is split into commands."""

    allow_redirection: bool
    terminators: tuple[str, ...]
    multiline_commands: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    """Everything the server says about an application, as it was at one moment."""

    generation: int
    built_at: str  # local time with its offset, ISO 8601, to the second
    commands: tuple[Command, ...]  # in the order help sorts them
    categories: tuple[Category, ...]  # grouped and ordered with the same help sort key
    descriptions: Mapping[str, Description]  # by path, every depth, each subcommand by its name and not its aliases
    help_topics: tuple[str, ...]  # the topics which are not commands
    shortcuts: tuple[Shortcut, ...]
    aliases: tuple[Alias, ...]
    macros: tuple[Macro, ...]
    typing: TypingRules
    quotes_kept: frozenset[str]  # the commands whose preserve_quotes is set; not served, but used to find a path
    error: str | None  # why the whole build failed; else None
    stale_reason: str | None = None  # latest rebuild failure when serving a previous successful build


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _command_summary(doc: str | None, parser: Cmd2ArgumentParser | None) -> str:
    """Return a command's one-line description: the first block of its docstring, else its parser's description."""
    if doc:
        # What "help -v" shows.
        return plain_text(strip_doc_annotations(doc))
    if parser is not None:
        return _parser_summary(parser)
    return ""


def _unparsed_description(path: str, summary: str, help_text: str, error: str | None) -> Description:
    """Return the description of a command which has no parser, or which could not be described."""
    return Description(
        path=path,
        summary=summary,
        usage="",
        help=help_text,
        has_parser=False,
        arguments=(),
        exclusive_groups=(),
        subcommands=(),
        subcommand_required=False,
        error=error,
    )


def _describe_command(app: Cmd, name: str) -> tuple[Command, dict[str, Description], bool]:
    """Describe one command. Raise whatever cmd2 raises when it cannot be done."""
    func = app.get_command_func(name)
    if func is None:
        raise LookupError("cmd2 has no function for the command")
    category = plain_text(app.get_command_category(func))
    parser = app.command_parsers.get(func)
    summary = _command_summary(func.__doc__, parser)
    if parser is None:
        keeps_quotes = False
        text = plain_text(inspect.cleandoc(func.__doc__)) if func.__doc__ else ""
        descriptions = {name: _unparsed_description(name, summary, text, None)}
    else:
        spec = app.get_argparse_command_spec(func)
        keeps_quotes = spec is not None and spec.preserve_quotes
        terminators = app.statement_parser.terminators
        descriptions = describe_parser(parser, name, summary, terminators, keeps_quotes=keeps_quotes)
    top = descriptions[name]
    command = Command(
        name=plain_text(name),
        category=category,
        summary=summary,
        has_parser=top.has_parser,
        subcommands=tuple(subcommand.typed for subcommand in top.subcommands),
        error=None,
    )
    return command, descriptions, keeps_quotes


def _failed_command(app: Cmd, name: str, exc: Exception) -> tuple[Command, dict[str, Description]]:
    """Return a command which could not be described, still listed, with the reason."""
    try:
        func = app.get_command_func(name)
        category = plain_text(app.get_command_category(func)) if func is not None else ""
    except Exception:  # noqa: BLE001
        category = ""
    error = plain_text(f"This command could not be described: {type(exc).__name__}: {exc}")
    command = Command(name=plain_text(name), category=category, summary="", has_parser=False, subcommands=(), error=error)
    return command, {name: _unparsed_description(name, "", "", error)}


def build_snapshot(app: Cmd, generation: int, leave_out: Collection[str] = ()) -> Snapshot:
    """Describe the whole application. Call it on the main thread only: it asks cmd2 for every command's parser."""
    commands: list[Command] = []
    descriptions: dict[str, Description] = {}
    quotes_kept: set[str] = set()
    sort_key = cmd2.utils.DEFAULT_STR_SORT_KEY
    visible = sorted(app.get_visible_commands(), key=sort_key)
    included = [name for name in visible if name not in leave_out]
    by_category: dict[str, list[Command]] = {}
    for name in included:
        try:
            command, found, keeps_quotes = _describe_command(app, name)
        except Exception as exc:  # noqa: BLE001 - one command's failure is its own
            command, found = _failed_command(app, name, exc)
        else:
            if keeps_quotes:
                quotes_kept.add(command.name)
        commands.append(command)
        by_category.setdefault(command.category, []).append(command)
        descriptions.update(found)
    parser = app.statement_parser
    topics = sorted((topic for topic in app.get_help_topics() if topic not in visible), key=sort_key)

    def by_name(item: tuple[str, Any]) -> Any:
        return sort_key(item[0])

    return Snapshot(
        generation=generation,
        built_at=_now(),
        commands=tuple(commands),
        categories=tuple(Category(name, tuple(by_category[name])) for name in sorted(by_category, key=sort_key)),
        descriptions=descriptions,
        help_topics=tuple(plain_text(topic) for topic in topics),
        shortcuts=tuple(
            Shortcut(plain_text(shortcut), plain_text(command)) for shortcut, command in sorted(parser.shortcuts, key=by_name)
        ),
        aliases=tuple(Alias(plain_text(n), plain_text(v)) for n, v in sorted(app.aliases.items(), key=by_name)),
        macros=tuple(
            Macro(plain_text(n), plain_text(m.value), m.minimum_arg_count) for n, m in sorted(app.macros.items(), key=by_name)
        ),
        typing=TypingRules(
            allow_redirection=bool(app.allow_redirection),
            terminators=tuple(plain_text(t) for t in parser.terminators),
            multiline_commands=tuple(plain_text(c) for c in parser.multiline_commands if c in included),
        ),
        quotes_kept=frozenset(quotes_kept),
        error=None,
    )


# What is served until the first description has been built: before cmdloop() has run preloop(), for one.
_NOT_BUILT = "The description has not been built yet."


def failed_snapshot(generation: int, error: str) -> Snapshot:
    """Return an empty snapshot which carries the reason the build failed."""
    return Snapshot(
        generation=generation,
        built_at=_now(),
        commands=(),
        categories=(),
        descriptions={},
        help_topics=(),
        shortcuts=(),
        aliases=(),
        macros=(),
        typing=TypingRules(allow_redirection=False, terminators=(), multiline_commands=()),
        quotes_kept=frozenset(),
        error=plain_text(error),
    )


@dataclass(frozen=True)
class CommandList:
    """The answer to "list the commands"."""

    generation: int
    built_at: str
    categories: tuple[Category, ...]  # in the order help shows them
    help_topics: tuple[str, ...]
    typing: TypingRules
    error: str | None  # why there is no description to answer from: none has been built yet, or a build failed
    stale_reason: str | None = None


@dataclass(frozen=True)
class CommandDescription:
    """The answer to "describe a command"."""

    generation: int
    built_at: str
    description: Description
    stale_reason: str | None = None


@dataclass(frozen=True)
class Tables:
    """The answer to "list the shortcuts, aliases and macros"."""

    generation: int
    built_at: str
    shortcuts: tuple[Shortcut, ...]
    aliases: tuple[Alias, ...]
    macros: tuple[Macro, ...]
    error: str | None  # why there is no description to answer from: none has been built yet, or a build failed
    stale_reason: str | None = None


class UnknownCommandError(LookupError):
    """No such command or subcommand. str() says what is missing and names what exists."""


class DescriptionUnavailableError(LookupError):
    """No description to answer from: none has been built yet, or a build failed. str() says which."""


def answer_list_commands(snapshot: Snapshot) -> CommandList:
    """List the commands by category, in the order help shows them."""
    return CommandList(
        generation=snapshot.generation,
        built_at=snapshot.built_at,
        categories=snapshot.categories,
        help_topics=snapshot.help_topics,
        typing=snapshot.typing,
        error=snapshot.error,
        stale_reason=snapshot.stale_reason,
    )


def answer_describe_command(snapshot: Snapshot, command: str) -> CommandDescription:
    """Describe a command or a subcommand, given its path as typed ("server tag add"), or raise UnknownCommandError.

    Where the snapshot holds no description, raise DescriptionUnavailableError, which says why.

    The path is split into words as the prompt splits a command line. The first is a command's name, which the prompt
    never takes quoted. Each word after it is a subcommand's name if the prompt would take it as that name: as it is
    served, or quoted.
    """
    if snapshot.error is not None:
        raise DescriptionUnavailableError(f"No command can be described: {snapshot.error}")
    try:
        words = shlex_split(command)  # with their quotes, as the prompt keeps them
    except ValueError as error:  # a quotation which is never closed
        raise UnknownCommandError(f'"{command.strip()}" cannot be split into words as the prompt would: {error}.') from error
    path = " ".join(words)
    commands = {listed.name for listed in snapshot.commands}
    description = snapshot.descriptions.get(words[0]) if words and words[0] in commands else None
    if description is None:
        names = ", ".join(listed.name for listed in snapshot.commands)
        raise UnknownCommandError(f'There is no command "{path}". The commands are: {names}.')
    reading = _Reading(StatementParser(terminators=snapshot.typing.terminators), words[0] in snapshot.quotes_kept)
    # Each word after the first is a subcommand of the one before it, by its name or by an alias, as argparse takes it.
    # The walk stops at the first word which is not, and that word's parent says what could have followed it.
    for word in words[1:]:
        parent = description
        taken = reading.argument_for(word)
        found = next((sub for sub in parent.subcommands if taken in (sub.name, *sub.aliases)), None)
        description = None if found is None else snapshot.descriptions.get(f"{parent.path} {found.typed}")
        if description is None:
            names = ", ".join(sub.typed for sub in parent.subcommands)
            if names:
                raise UnknownCommandError(f'There is no subcommand "{path}". "{parent.path}" has: {names}.')
            raise UnknownCommandError(f'There is no subcommand "{path}": "{parent.path}" has no subcommands.')
    return CommandDescription(
        generation=snapshot.generation, built_at=snapshot.built_at, description=description, stale_reason=snapshot.stale_reason
    )


def answer_tables(snapshot: Snapshot) -> Tables:
    """Return the shortcuts, aliases and macros."""
    return Tables(
        generation=snapshot.generation,
        built_at=snapshot.built_at,
        shortcuts=snapshot.shortcuts,
        aliases=snapshot.aliases,
        macros=snapshot.macros,
        error=snapshot.error,
        stale_reason=snapshot.stale_reason,
    )


# ---------------------------------------------------------------------------------------------------------------------
# Part 2: Serving
#
# Keep the latest description of a cmd2 application, rebuilt on the main thread and never while a command is in progress,
# and serve it over MCP from a worker thread.
# ---------------------------------------------------------------------------------------------------------------------

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
LIBRARY_LOGGERS = ("uvicorn", "mcp")  # the top-level logger of each library the server uses
RECORDS_KEPT = 50
RECORDS_SHOWN = 5  # by mcp_status()

# What a client gives its model about this server.
INSTRUCTIONS = (
    "This server describes the commands of an interactive command-line application which a person is using. It cannot "
    "run them. To help the person, answer with a command line for them to type. Call list_commands first, and "
    "describe_command before giving a command's arguments. The description reflects the last successful rebuild. "
    "If stale_reason is set, tell the person that the available commands may have changed."
)


class _KeepRecords(logging.Handler):
    """Keeps the last RECORDS_KEPT records it is given, and writes them nowhere."""

    def __init__(self) -> None:
        super().__init__()
        self.kept: deque[logging.LogRecord] = deque(maxlen=RECORDS_KEPT)

    def emit(self, record: logging.LogRecord) -> None:
        self.kept.append(record)


class _SharedLogging:
    """The changes to the libraries' loggers, owned by every run in the process together."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holds = 0
        self._saved: dict[str, bool] = {}  # each library logger's propagate, as it was found
        self._handler = _KeepRecords()  # one for the process, so the records outlive any run

    def take(self) -> None:
        """Take a hold. The first one saves what it finds and makes the changes."""
        with self._lock:
            if self._holds == 0:
                for name in LIBRARY_LOGGERS:
                    logger = logging.getLogger(name)
                    self._saved[name] = logger.propagate
                    logger.addHandler(self._handler)
                    logger.propagate = False
            self._holds += 1

    def release(self) -> None:
        """Let go of a hold. The last one removes the handler it added and puts each propagate back."""
        with self._lock:
            if self._holds == 0:
                return
            self._holds -= 1
            if self._holds == 0:
                for name, propagate in self._saved.items():
                    logger = logging.getLogger(name)
                    logger.removeHandler(self._handler)
                    logger.propagate = propagate
                self._saved = {}

    @property
    def holds(self) -> int:
        """The number of runs holding the changes."""
        with self._lock:
            return self._holds

    def records(self) -> list[logging.LogRecord]:
        """The last RECORDS_KEPT records of the libraries, oldest first."""
        with self._handler.lock:  # emit() appends under the same lock, on a server's thread
            return list(self._handler.kept)


_shared_logging = _SharedLogging()  # one for the module


@contextlib.contextmanager
def _root_logger_left_alone() -> Iterator[None]:
    """Hold a temporary handler on the root logger, so that logging.basicConfig(), which MCPServer() calls, does nothing.

    The root logger's level is not touched.
    """
    root = logging.getLogger()
    placeholder = logging.NullHandler()
    root.addHandler(placeholder)
    try:
        yield
    finally:
        root.removeHandler(placeholder)


@contextlib.contextmanager
def _sigint_deferred() -> Iterator[None]:
    """Hold off Ctrl-C until the block has ended, then deliver it to the handler which was there before.

    A start takes something (the hold on the logging, the socket, the worker) and records it in its run inside one of
    these, so that an interrupt never falls between the two: whatever the start has taken, its run knows of. cmd2's
    sigint_protection cannot do this for the first start, because cmdloop() installs cmd2's handler after it.

    Off the main thread it does nothing: signal.signal() cannot be called there, and Python runs signal handlers on the
    main thread alone. A handler which is not a function (SIG_IGN or SIG_DFL) is left as it is installed.
    """
    saved = signal.getsignal(signal.SIGINT) if threading.current_thread() is threading.main_thread() else None
    if not callable(saved):
        yield
        return
    arrived: list[tuple[int, FrameType | None]] = []  # the first interrupt which arrived, if one did

    def defer(signum: int, frame: FrameType | None) -> None:
        if not arrived:
            arrived.append((signum, frame))

    signal.signal(signal.SIGINT, defer)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, saved)
        if arrived:
            saved(*arrived[0])  # Python's own handler raises KeyboardInterrupt here: after the block, whatever it did


_run_numbers = itertools.count(1)  # each run of a server in the process takes the next


class _Run:
    """One run of the server, and everything it owns. A worker touches its own run and nothing else.

    The main thread and the worker both write to a run, and its lock decides which came first. The worker records its
    detail and outcome together under it. mcp_stop() asks for the stop under it, and after its wait for the worker, gives
    up on the worker if, under it, the worker has not recorded its outcome yet. mcp_status()
    reads the fields together under it. Neither thread holds it while it waits for the other. It also makes the run's
    hold on the logging taken and let go of once. It is reentrant, so that serving() can be asked while it is held.
    """

    def __init__(self, port: int) -> None:
        self.number = next(_run_numbers)
        self.port = port  # the port asked for until the socket is bound; then the one read back from the socket
        self.url = f"http://{HOST}:{port}/mcp"
        self.sock: socket.socket | None = None
        self.server: Any = None  # the uvicorn.Server
        self.worker: threading.Thread | None = None  # a daemon, named f"mcp-server-{number}"; set once it has started
        self.stop_requested = False  # mcp_stop() was called for it
        self.stop_finished = False  # a call of mcp_stop() did all it does; Ctrl-C can cut one short before then
        self.abandoned = False  # mcp_stop()'s wait ended before the worker had recorded its outcome
        self.outcome: str | None = None  # "stopped", "failed" or "cancelled", set by the worker when it ends
        self.detail: str | None = None  # the error it ended with, as text
        self.problem: str | None = None  # why this run is not serving, for the person
        self.lock = threading.RLock()
        self._holds_logging = False

    def close_socket(self) -> None:
        """Release the listener on either worker exit or stop, whichever comes first."""
        with self.lock, contextlib.suppress(OSError):
            if self.sock is not None:
                self.sock.close()  # idempotent, including when uvicorn has already closed it

    def serving(self) -> bool:
        """Whether it serves: no stop was asked for, the worker is alive and has recorded no outcome, and the server started.

        uvicorn's started stays set while it shuts down, after it has closed the listener, so it alone is not enough.
        """
        with self.lock:
            return (
                not self.stop_requested
                and self.outcome is None
                and self.worker is not None
                and self.worker.is_alive()
                and self.server is not None
                and bool(self.server.started)
            )

    def take_logging(self) -> None:
        """Take this run's hold on the changes to the libraries' logging."""
        with self.lock:
            _shared_logging.take()
            self._holds_logging = True

    def release_logging(self) -> None:
        """Let go of this run's hold once, whoever calls it and however often. Nothing for a run which took none.

        Ctrl-C is held off until it is done, as a start holds it off while it takes the hold. An interrupt between the run
        forgetting its hold and the hold being let go of would leave the libraries' logging changed for good.
        """
        with _sigint_deferred(), self.lock:
            if self._holds_logging:
                self._holds_logging = False
                _shared_logging.release()


class _NotServingError(Exception):
    """A start which did not end with the server serving. str() is the reason, for the person."""


def _record_line(record: logging.LogRecord) -> str:
    """A log record on one line of plain text: its time, its thread's name, its level and its message."""
    when = time.strftime("%H:%M:%S", time.localtime(record.created))
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - a status never raises: logging's own handlers also catch whatever formatting raises
        message = str(record.msg)  # arguments which do not fit the format: the format, as it was logged
    return plain_text(f"{when} {record.threadName} {record.levelname}: {message}")


if TYPE_CHECKING:  # pragma: no cover
    _Base = Cmd
else:
    _Base = object


class McpServerMixin(_Base):
    """Comes before cmd2.Cmd in the bases: class FleetConsole(McpServerMixin, cmd2.Cmd).

    The description is rebuilt at three moments: when the outermost cmdloop() starts, just before each top-level
    prompt, and when the outermost call of onecmd_plus_hooks() ends, whether it returns or raises. It is never rebuilt
    while a command is in progress, so a continuation prompt of a multiline command publishes nothing.

    An application which overrides pre_prompt() changes its commands before it calls super().pre_prompt(), and one
    which overrides onecmd_plus_hooks() changes none after super() returns. A change made after the rebuild is not
    seen until the next one.

    The outermost cmdloop() calls mcp_start(), which serves the description over MCP on 127.0.0.1 from a worker thread,
    and mcp_stop() when the loop ends. An application which does not use cmdloop() calls the two itself.
    """

    MCP_START_TIMEOUT = 5.0  # seconds to wait for the server to begin serving
    MCP_STOP_TIMEOUT = 3.0  # seconds to wait for the worker to end
    MCP_SHUTDOWN_TIMEOUT = 2  # uvicorn's timeout_graceful_shutdown

    mcp_snapshot: Snapshot  # the latest; replaced whole, never changed
    mcp_port: int | None
    mcp_name: str
    mcp_leave_out: frozenset[str]  # commands which are never described
    mcp_build_error: str | None  # why the latest build failed as a whole; None once one has succeeded
    _mcp_depth: int  # calls of onecmd_plus_hooks() in progress
    _mcp_loops: int  # calls of cmdloop() in progress
    _mcp_starting: bool  # from the start of the outermost cmdloop() until preloop() has returned: nothing is built
    _mcp_run: _Run | None  # the latest run of the server; it stays after it is stopped, to say what became of it

    def __init__(
        self,
        *args: Any,
        mcp_port: int | None = DEFAULT_PORT,
        mcp_name: str = "cmd2 application",
        mcp_leave_out: Collection[str] = (),
        **kwargs: Any,
    ) -> None:
        """Take the mixin's own arguments, and pass every other one to the next class in the bases.

        :param mcp_port: the port to serve on; None for no server
        :param mcp_name: the name the server gives itself to a client
        :param mcp_leave_out: the names of commands which are never described
        """
        self.mcp_port = mcp_port
        self.mcp_name = mcp_name
        self.mcp_leave_out = frozenset(mcp_leave_out)
        self.mcp_snapshot = failed_snapshot(0, _NOT_BUILT)
        self.mcp_build_error = None
        self._mcp_depth = 0
        self._mcp_loops = 0
        self._mcp_starting = False
        self._mcp_run = None
        # The next constructor may call our command hooks while it is still configuring the application.
        self._mcp_initializing = True
        super().__init__(*args, **kwargs)
        self._mcp_initializing = False

    def cmdloop(self, intro: RenderableType = "") -> int:
        """Start before the loop starts, describe the application once preloop() has returned, and stop when it ends.

        Until preloop() has returned, the application may still change which commands there are and how. Nothing from
        before then is served, a description left from an earlier loop included: the server answers that the
        description has not been built yet. _cmdloop() builds the first one.
        """
        outermost = self._mcp_loops == 0 and self._mcp_depth == 0 and not self._mcp_initializing
        self._mcp_loops += 1
        try:
            if outermost:
                self._mcp_starting = True
                if self.mcp_snapshot.error != _NOT_BUILT:
                    self.mcp_snapshot = failed_snapshot(self.mcp_snapshot.generation + 1, _NOT_BUILT)
                self.mcp_build_error = None
                self.mcp_start()  # the server, which serves no description until _cmdloop() builds the first
            return super().cmdloop(intro)
        finally:
            self._mcp_loops -= 1
            if outermost:
                self._mcp_starting = False
                self.mcp_stop()  # safe to call twice, and after a start which failed

    def _cmdloop(self) -> None:
        """Build the first description once cmdloop() has run preloop(), before the first line is read.

        cmd2 has no public method there. Its cmdloop() runs the preloop hooks and preloop(), prints the intro and calls
        this private one, which runs the startup commands and then reads each line. pre_prompt() runs only when input
        is a terminal, so it cannot be the moment: with input from a pipe, nothing would be described until a command
        had run. A loop run inside a command, or inside preloop(), calls this too, and builds nothing: only the outermost
        loop's call ends the start.
        """
        if self._mcp_starting and self._mcp_loops == 1:
            self._mcp_starting = False
            self._mcp_rebuild()
        super()._cmdloop()

    def pre_prompt(self) -> None:
        """Rebuild the description just before a top-level prompt appears."""
        super().pre_prompt()
        self._mcp_rebuild()  # does nothing at the continuation prompt of a multiline command

    def onecmd_plus_hooks(self, line: str, *args: Any, **kwargs: Any) -> bool:
        """Run the line as cmd2 does, then rebuild the description if this call is the outermost one."""
        self._mcp_depth += 1
        try:
            return super().onecmd_plus_hooks(line, *args, **kwargs)
        finally:
            self._mcp_depth -= 1
            self._mcp_rebuild()  # returns at once when a command is still in progress

    def mcp_start(self) -> None:
        """Build the first description, then serve it from a worker thread.

        When cmdloop() calls it, it does not build: cmdloop() builds the first description once preloop() has returned.

        Does no more than build when mcp_port is None or this application is serving already. A start which fails is one
        warning, and the application carries on without a server: it never raises an Exception.

        Ctrl-C during a start is another matter. Before cmdloop() has installed cmd2's handler, nothing holds it off for
        long, so a KeyboardInterrupt can arise anywhere in a start. The start then undoes what it got done, through
        mcp_stop(), and raises the KeyboardInterrupt again, whether cmdloop() or the application called it; cmdloop()'s
        own mcp_stop() afterwards finds nothing left to do. While the start takes the logging, binds its socket and
        starts its worker, Ctrl-C is held off until the run has recorded what was taken, so that the undoing knows of it.
        """
        self._mcp_rebuild()
        if self.mcp_port is None or (self._mcp_run is not None and self._mcp_run.serving()):
            return
        if self._mcp_run is not None:
            # A run which is neither serving nor stopped (its worker ended by itself, perhaps with an error) may still hold
            # its socket. Undo it before it is replaced. A run which was stopped is replaced at once, while its worker, if
            # it has one still alive, finishes with that run alone.
            self.mcp_stop()
        # The attempt is recorded before anything can fail: from here on, whatever goes wrong, mcp_status() has a run to
        # report and mcp_stop() has a run to undo.
        run = self._mcp_run = _Run(self.mcp_port)
        try:
            self._mcp_start_serving(run)
        except KeyboardInterrupt:
            self.mcp_stop()
            raise
        except Exception as error:  # noqa: BLE001 - a start which fails is a warning, and the application carries on
            why = str(error) if isinstance(error, _NotServingError) else f"{type(error).__name__}: {error}"
            run.problem = plain_text(f"MCP server not started on port {run.port}: {why.rstrip('.')}. Continuing without it.")
            self.mcp_stop()
            # A warning which cannot be written has nowhere else to go, and a start which fails never raises.
            with contextlib.suppress(Exception):
                self.pwarning(run.problem)

    def _mcp_start_serving(self, run: _Run) -> None:
        """Take each step of a start in turn, recording in the run what it has done. Raise if the server is not serving."""
        try:
            # Neither is a dependency of cmd2, so neither is imported at the top of this file. The SDK comes first, so that
            # a missing one is the one named; mcp.server.mcpserver is new in its version 2. _mcp_asgi_app() imports from it.
            importlib.import_module("mcp.server.mcpserver")
            import uvicorn
        except ImportError as error:
            raise _NotServingError(
                f"the MCP SDK cannot be imported ({error}). Install it with: uv sync --group examples"
            ) from error
        # Each of the three steps which take something is held together with its recording in the run.
        with _sigint_deferred():
            run.take_logging()  # before anything of the server can log
        with _sigint_deferred():
            run.sock = socket.create_server((HOST, run.port))
            run.port = run.sock.getsockname()[1]  # the one the system chose, when 0 was asked for
            run.url = f"http://{HOST}:{run.port}/mcp"
        # Neither log_level nor access_log=False: each changes loggers which are not the server's to change.
        config = uvicorn.Config(self._mcp_asgi_app(), log_config=None, timeout_graceful_shutdown=self.MCP_SHUTDOWN_TIMEOUT)
        run.server = uvicorn.Server(config)
        worker = threading.Thread(target=self._mcp_serve, args=(run,), name=f"mcp-server-{run.number}", daemon=True)
        with _sigint_deferred():
            worker.start()
            # Only once it has started, so that a thread which could not be started is never joined; and before Ctrl-C,
            # so that a worker which runs is always one its run knows of, which mcp_stop() can wait for or give up on.
            run.worker = worker
        deadline = time.monotonic() + self.MCP_START_TIMEOUT
        while not run.server.started and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not run.serving():
            with run.lock:
                ended = run.detail or run.outcome
            if ended is not None or not worker.is_alive():
                raise _NotServingError(f"the server ended before it began serving: {ended}")
            raise _NotServingError(f"the server did not begin serving within {self.MCP_START_TIMEOUT} seconds")

    @staticmethod
    def _mcp_serve(run: _Run) -> None:
        """The worker's target: serve until the server is told to stop, then record how it ended. Never prints.

        It is given its run and touches nothing else, so a worker which outlives its command loop does no harm.
        """
        try:
            detail: str | None = None
            try:
                run.server.run(sockets=[run.sock])
            except BaseException as error:  # noqa: BLE001 - SystemExit too: nothing may reach threading.excepthook
                detail = plain_text(f"{type(error).__name__}: {error}")
            else:
                if not run.server.started:
                    detail = "the server returned before it had started"
            # The detail and the outcome are recorded together, under the lock under which mcp_stop() decides whether it
            # has given up on this worker. If it has, this worker was cancelled, whatever happened. If this comes first,
            # mcp_stop() keeps what is recorded here, and does not give up on the worker.
            with run.lock:
                run.detail = detail
                if run.abandoned:
                    run.outcome = "cancelled"  # the detail, if any, is kept: it is the expected result of being cancelled
                elif detail is None:
                    run.outcome = "stopped"
                else:
                    run.outcome = "failed"
        finally:
            try:
                run.close_socket()
            finally:
                run.release_logging()

    def mcp_stop(self) -> None:
        """Stop serving: undo what the start got done, in whatever state it finds the run.

        Does nothing when there is no run, or when a stop of it has finished already. A stop which Ctrl-C cut short before
        it had finished is finished by the next one, so stopping again is always enough. Otherwise it asks the server to
        stop, and waits a while for the worker. Whether the worker has ended or not, it then closes the socket, and lets go
        of the logging where no worker started; a worker always lets go of it itself, as its last act. Ctrl-C during the
        wait does not prevent that; it is raised once it is done. The run stays, so that mcp_status() can say what became
        of it; the next start replaces it.
        """
        run = self._mcp_run
        if run is None:
            return
        with run.lock:
            if run.stop_finished:
                return
            run.stop_requested = True  # from now on run.serving() is false and mcp_url is None
            if run.server is not None:
                run.server.should_exit = True
        try:
            if run.worker is not None:
                run.worker.join(self.MCP_STOP_TIMEOUT)  # never with the lock held: the worker takes it to record its outcome
        finally:
            # This happens even when Ctrl-C ends the wait: whatever the worker is doing, the port is let go of.
            # Whether the worker has ended is never asked of the thread: on Python 3.11 and 3.12, a join() which Ctrl-C
            # interrupted leaves is_alive() false while the worker runs on. What the worker recorded, under the lock, says.
            worker = run.worker
            with run.lock:
                if worker is not None and run.outcome is None:
                    # The one place a run is given up on. The worker records that it was cancelled when it ends, and lets go
                    # of the logging then. A worker which recorded its outcome first keeps it, however long it lives on.
                    run.abandoned = True
            run.close_socket()
            if worker is None:
                run.release_logging()  # a start which failed before its worker started: nobody else will
            with run.lock:
                run.stop_finished = True  # only now: a stop which an interrupt ended before this line is done again

    @property
    def mcp_url(self) -> str | None:
        """The URL a client connects to while this application is serving; else None."""
        run = self._mcp_run
        return run.url if run is not None and run.serving() else None

    def mcp_status(self) -> list[str]:
        """Return lines which tell the person whether there is a server, and what it serves.

        They are made from the current run and this application's own state. A log record never decides what they say:
        the records are every run's in the process, so they are shown apart, under a heading which says so.

        Why there is no server is, of the reasons which hold, the first of: the problem the start met; the worker's
        failure; a stop which was asked for; how the worker ended by itself; and, with no run, --no-mcp or no start.
        """
        run = self._mcp_run
        lines = [f"No MCP server: {'--no-mcp was given' if self.mcp_port is None else 'it has not been started'}"]
        if run is not None:
            with run.lock:  # read together, as the worker records them together
                serving = run.serving()
                problem, outcome, detail, stop_requested = run.problem, run.outcome, run.detail, run.stop_requested
                cancelled = run.abandoned and run.worker is not None
                worker_alive = run.worker is not None and outcome is None  # it records one as it ends; see mcp_stop()
            if serving:
                lines[0] = f"Serving {run.url}"
            elif problem is not None:
                lines[0] = f"No MCP server: {problem}"
            elif outcome == "failed":
                lines[0] = f"No MCP server: it failed ({detail})"
            elif stop_requested:
                lines[0] = "No MCP server: it was stopped"
            elif outcome is not None:
                lines[0] = f"No MCP server: it ended by itself ({outcome})"
            if cancelled and worker_alive:
                lines.append(f"The worker of run {run.number} was cancelled, and has not ended yet")
            elif cancelled:
                ended = f"{outcome}: {detail}" if detail else outcome
                lines.append(f"The worker of run {run.number} was cancelled, and has ended ({ended})")
        snapshot = self.mcp_snapshot
        built = datetime.fromisoformat(snapshot.built_at).strftime("%H:%M:%S")
        count = f"{len(snapshot.commands)} commands in {len(snapshot.categories)} categories"
        lines.append(f"Description {snapshot.generation}, built {built}: {count}")
        failed = [command.name for command in snapshot.commands if command.error is not None]
        if failed:
            lines.append(f"{len(failed)} of them could not be described: {', '.join(failed)}")
        if self.mcp_build_error is not None:
            lines.append(f"The description is out of date: the last rebuild failed: {self.mcp_build_error}")
        records = _shared_logging.records()[-RECORDS_SHOWN:]
        if records:
            lines.append("Recent log records from every MCP server this process has run:")
            lines.extend(f"  {_record_line(record)}" for record in records)
        return lines

    def _mcp_asgi_app(self) -> Any:
        """Return the SDK's application, which serves the three tools. A seam for tests.

        Each tool reads the latest snapshot once, into a local, and answers from that alone: the main thread may publish a
        new one at any moment, and a snapshot never changes once it has been published.
        """
        from mcp.server import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError
        from mcp.types import ToolAnnotations

        with _root_logger_left_alone():  # MCPServer() calls logging.basicConfig()
            server = MCPServer(self.mcp_name, instructions=INSTRUCTIONS, version=getattr(cmd2, "__version__", ""))
        read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

        @server.tool(annotations=read_only)
        def list_commands() -> CommandList:
            """List the application's commands by category, in the order its help shows them.

            Each command includes its summary, whether a parser checks its arguments, and its subcommands as typed.
            Also listed: the help topics which are not commands, and the rules for typing a command line (which
            characters end a command, which commands go on over several lines, and whether output can be redirected).
            """
            snapshot = self.mcp_snapshot
            return answer_list_commands(snapshot)

        @server.tool(annotations=read_only)
        def describe_command(command: str) -> CommandDescription:
            """Describe one command: its usage, its help, its arguments, and its subcommands by name.

            command is a command's name, or a path with spaces, such as "server add", which names a subcommand. Each
            subcommand's typed field is the spelling to append to this path for the next lookup. See usage for arguments
            or an end-of-options marker needed to run the command at the prompt.
            Each argument's parser_default is declared by argparse. The application can supply a different value
            when the argument is omitted.
            """
            snapshot = self.mcp_snapshot
            try:
                return answer_describe_command(snapshot, command)
            except (UnknownCommandError, DescriptionUnavailableError) as error:
                if snapshot.stale_reason is not None:
                    raise ToolError(f"{error} The description is out of date: {snapshot.stale_reason}") from error
                raise ToolError(str(error)) from error

        @server.tool(annotations=read_only)
        def list_shortcuts_aliases_macros() -> Tables:
            """List the shortcuts, aliases and macros: other words the person can type, which stand for commands."""
            snapshot = self.mcp_snapshot
            return answer_tables(snapshot)

        return server.streamable_http_app(host=HOST, json_response=True, stateless_http=True)

    def _mcp_rebuild(self) -> None:
        """Publish a new description, unless a command is in progress or preloop() has not returned. Never raises an Exception.

        A build which fails as a whole keeps the description there is, or, when there is none yet, publishes an empty one
        which carries the error. Each failure is reported once, and again only if it comes back after a success.

        It holds cmd2's sigint_protection while it builds, which holds off Ctrl-C once cmdloop() has installed cmd2's
        handler: before the first line is read, before each prompt, and at the end of each command. A build in an
        mcp_start() which the application calls itself, before cmdloop() or without it, comes before that, so Ctrl-C there
        raises KeyboardInterrupt, which leaves the start before it has taken anything.
        """
        if self._mcp_depth != 0 or self._mcp_starting or self._mcp_initializing:
            return
        with self.sigint_protection:
            warnings: list[str] = []
            try:
                snapshot = self._mcp_build()
            except Exception as error:  # noqa: BLE001 - a rebuild never raises
                message = plain_text(f"{type(error).__name__}: {error}")
                previous = self.mcp_snapshot
                if previous.error is None:
                    if previous.stale_reason != message:
                        self.mcp_snapshot = replace(previous, stale_reason=message)
                elif previous.error != message:
                    self.mcp_snapshot = failed_snapshot(previous.generation + 1, message)
                if message != self.mcp_build_error:
                    warnings.append(f"MCP: the description could not be built: {message}")
                self.mcp_build_error = message
            else:
                reported = {(command.name, command.error) for command in self.mcp_snapshot.commands}
                self.mcp_snapshot = snapshot
                self.mcp_build_error = None
                warnings.extend(
                    f'MCP: "{command.name}": {command.error}'
                    for command in snapshot.commands
                    if command.error is not None and (command.name, command.error) not in reported
                )
            for warning in warnings:
                # A warning which cannot be written has nowhere else to go, and a rebuild never raises.
                with contextlib.suppress(Exception):
                    self.pwarning(warning)

    def _mcp_build(self) -> Snapshot:
        """Describe the application as the next generation. A seam for tests."""
        return build_snapshot(self, self.mcp_snapshot.generation + 1, self.mcp_leave_out)


# ---------------------------------------------------------------------------------------------------------------------
# Part 3: The demonstration
#
# A pretend fleet console: servers, services and deployments held in memory. No command does anything outside the
# process; each prints what it would have done. It is here to give the describing code every kind of thing to describe.
# ---------------------------------------------------------------------------------------------------------------------

SERVERS = "Servers"
DEPLOYMENTS = "Deployments"
PLUGINS = "Plugins"
MCP = "MCP"


class BackupCommands(cmd2.CommandSet):
    """Two commands which exist only while "plugin load backups" is in effect."""

    DEFAULT_CATEGORY = PLUGINS

    backup_parser = Cmd2ArgumentParser(description="Back up a service.")
    backup_parser.add_argument("service", help="the service to back up")

    @cmd2.with_argparser(backup_parser)
    def do_backup(self, args: argparse.Namespace) -> None:
        """Back up a service."""
        self._cmd.poutput(f"Would back up {args.service}.")

    restore_parser = Cmd2ArgumentParser(description="Restore a service from its latest backup.")
    restore_parser.add_argument("service", help="the service to restore")

    @cmd2.with_argparser(restore_parser)
    def do_restore(self, args: argparse.Namespace) -> None:
        """Restore a service from its latest backup."""
        self._cmd.poutput(f"Would restore {args.service} from its latest backup.")


class FleetConsole(McpServerMixin, cmd2.Cmd):
    """A pretend fleet console, which serves a description of its own commands over MCP."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Pass every argument on; the CommandSet is loaded by "plugin load", so none is loaded at the start."""
        super().__init__(*args, auto_load_commands=False, **kwargs)
        self.prompt = "fleet> "
        self.servers: dict[str, dict[str, Any]] = {
            "web-1": {"region": "us-east", "tags": {"web"}},
            "web-2": {"region": "eu-west", "tags": {"web"}},
            "db-1": {"region": "us-east", "tags": {"db"}},
        }
        self.deployments: dict[str, str] = {"api": "1.4.2", "site": "2.0.0"}  # service -> the version which is deployed
        self.backups = BackupCommands()

    def preloop(self) -> None:
        """Say where the server is. cmd2 calls this after the mixin has started it, so the address is the real one."""
        super().preloop()
        url = self.mcp_url
        if url is not None:
            self.poutput(f"Fleet console. MCP server: {url} (describes commands, never runs them)")
        else:
            self.poutput('Fleet console. No MCP server: see "mcp status".')

    def server_names(self) -> Choices:
        """Complete a server's name from the pretend fleet. A choices provider, so it is flagged and never called."""
        return Choices.from_values(sorted(self.servers))

    # -- Servers: subcommands, one nested two deep, and a choices provider ----------------------------------------------

    server_parser = Cmd2ArgumentParser(description="Manage the servers of the fleet.")
    server_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.with_argparser(server_parser)
    @cmd2.with_category(SERVERS)
    def do_server(self, args: argparse.Namespace) -> None:
        """Manage the servers of the fleet."""
        args.cmd2_subcommand_func(args)

    server_list_parser = Cmd2ArgumentParser(description="List the servers.")

    @cmd2.as_subcommand_to("server", "list", server_list_parser, help="list the servers")
    def server_list(self, _: argparse.Namespace) -> None:
        """List the servers."""
        for name, server in sorted(self.servers.items()):
            self.poutput(f"{name}  {server['region']}  {','.join(sorted(server['tags']))}")

    server_add_parser = Cmd2ArgumentParser(description="Add a server.")
    server_add_parser.add_argument("name", help="the new server's name")
    server_add_parser.add_argument("--region", default="us-east", help="where the server runs")

    @cmd2.as_subcommand_to("server", "add", server_add_parser, help="add a server")
    def server_add(self, args: argparse.Namespace) -> None:
        """Add a server."""
        self.servers[args.name] = {"region": args.region, "tags": set()}
        self.poutput(f"Would add {args.name} in {args.region}.")

    server_tag_parser = Cmd2ArgumentParser(description="Change a server's tags.")
    server_tag_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.as_subcommand_to("server", "tag", server_tag_parser, help="change a server's tags")
    def server_tag(self, args: argparse.Namespace) -> None:
        """Change a server's tags."""
        args.cmd2_subcommand_func(args)

    server_tag_add_parser = Cmd2ArgumentParser(description="Add tags to a server.")
    server_tag_add_parser.add_argument("name", choices_provider=server_names, help="the server")
    server_tag_add_parser.add_argument("tag", nargs="+", help="the tags to add")

    @cmd2.as_subcommand_to("server tag", "add", server_tag_add_parser, help="add tags")
    def server_tag_add(self, args: argparse.Namespace) -> None:
        """Add tags to a server."""
        self.poutput(f"Would tag {args.name} with {', '.join(args.tag)}.")

    server_tag_remove_parser = Cmd2ArgumentParser(description="Remove a tag from a server.")
    server_tag_remove_parser.add_argument("name", choices_provider=server_names, help="the server")
    server_tag_remove_parser.add_argument("tag", help="the tag to remove")

    @cmd2.as_subcommand_to("server tag", "remove", server_tag_remove_parser, help="remove a tag")
    def server_tag_remove(self, args: argparse.Namespace) -> None:
        """Remove a tag from a server."""
        self.poutput(f"Would remove the tag {args.tag} from {args.name}.")

    # -- Servers: an nargs range -----------------------------------------------------------------------------------------

    restart_parser = Cmd2ArgumentParser(description="Restart one to three servers.")
    restart_parser.add_argument("name", nargs=(1, 3), choices_provider=server_names, help="the servers to restart")

    @cmd2.with_argparser(restart_parser)
    @cmd2.with_category(SERVERS)
    def do_restart(self, args: argparse.Namespace) -> None:
        """Restart one to three servers."""
        self.poutput(f"Would restart {', '.join(args.name)}.")

    # -- Servers: @with_argument_list, and a plain do_* command -----------------------------------------------------------

    @cmd2.with_argument_list
    @cmd2.with_category(SERVERS)
    def do_note(self, args: list[str]) -> None:
        """Keep a note about the fleet. Takes the rest of the line."""
        self.poutput(f"Would keep the note: {' '.join(args)}")

    @cmd2.with_category(SERVERS)
    def do_status(self, _: cmd2.Statement) -> None:
        """Show how big the fleet is."""
        self.poutput(f"{len(self.servers)} servers, {len(self.deployments)} deployed services.")

    # -- Deployments: a positional, a required option, choices with a default, a flag; a type and exclusive options -----

    deploy_parser = Cmd2ArgumentParser(description="Deploy a version of a service.")
    deploy_parser.add_argument("service", help="the service to deploy")
    deploy_parser.add_argument("--version", required=True, help="the version to deploy")
    deploy_parser.add_argument("--env", choices=["dev", "staging", "prod"], default="dev", help="where to deploy it")
    deploy_parser.add_argument("--dry-run", action="store_true", help="only say what would happen")

    @cmd2.with_argparser(deploy_parser)
    @cmd2.with_category(DEPLOYMENTS)
    def do_deploy(self, args: argparse.Namespace) -> None:
        """Deploy a version of a service."""
        self.poutput(f"Would deploy {args.service} {args.version} to {args.env}{' (dry run)' if args.dry_run else ''}.")

    logs_parser = Cmd2ArgumentParser(description="Show a service's logs.")
    logs_parser.add_argument("service", help="the service whose logs to show")
    logs_parser.add_argument("-n", "--lines", type=int, default=10, help="how many lines to show")
    logs_group = logs_parser.add_mutually_exclusive_group()
    logs_group.add_argument("--follow", action="store_true", help="keep showing new lines")
    logs_group.add_argument("--since", help="show lines since this time, such as 10m")

    @cmd2.with_argparser(logs_parser)
    @cmd2.with_category(DEPLOYMENTS)
    def do_logs(self, args: argparse.Namespace) -> None:
        """Show a service's logs."""
        what = "follow" if args.follow else f"since {args.since}" if args.since else f"last {args.lines} lines"
        self.poutput(f"Would show the logs of {args.service}: {what}.")

    @cmd2.with_annotated
    @cmd2.with_category(DEPLOYMENTS)
    def do_scale(self, service: str, replicas: int) -> None:
        """Set how many replicas of a service run."""
        self.poutput(f"Would scale {service} to {replicas} replicas.")

    # -- Plugins: a CommandSet loaded and unloaded while the application runs; a category disabled and enabled ---------

    plugin_parser = Cmd2ArgumentParser(description="Load and unload plugins.")
    plugin_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.with_argparser(plugin_parser)
    @cmd2.with_category(PLUGINS)
    def do_plugin(self, args: argparse.Namespace) -> None:
        """Load and unload plugins."""
        args.cmd2_subcommand_func(args)

    plugin_load_parser = Cmd2ArgumentParser(description="Load a plugin, which adds commands.")
    plugin_load_parser.add_argument("name", choices=["backups"], help="the plugin to load")

    @cmd2.as_subcommand_to("plugin", "load", plugin_load_parser, help="load a plugin")
    def plugin_load(self, _: argparse.Namespace) -> None:
        """Load the backups plugin, which adds "backup" and "restore"."""
        # Asked first, so that any error which registering raises is a real one, and reaches cmd2's handler as it is.
        if self.backups in self.find_commandsets(BackupCommands):
            self.pwarning("The backups plugin is loaded already.")
            return
        self.register_command_set(self.backups)
        self.poutput("Loaded the backups plugin: backup, restore.")

    plugin_unload_parser = Cmd2ArgumentParser(description="Unload a plugin, which removes its commands.")
    plugin_unload_parser.add_argument("name", choices=["backups"], help="the plugin to unload")

    @cmd2.as_subcommand_to("plugin", "unload", plugin_unload_parser, help="unload a plugin")
    def plugin_unload(self, _: argparse.Namespace) -> None:
        """Unload the backups plugin."""
        # Asked first: unregistering a command set which is not registered does nothing, and says nothing.
        if self.backups not in self.find_commandsets(BackupCommands):
            self.pwarning("The backups plugin is not loaded.")
            return
        self.unregister_command_set(self.backups)
        self.poutput("Unloaded the backups plugin.")

    maintenance_parser = Cmd2ArgumentParser(description="Turn maintenance on, which disables the deployment commands.")
    maintenance_parser.add_argument("state", choices=["on", "off"], help="on disables the Deployments category")

    @cmd2.with_argparser(maintenance_parser)
    @cmd2.with_category(PLUGINS)
    def do_maintenance(self, args: argparse.Namespace) -> None:
        """Turn maintenance on or off. While it is on, the Deployments commands are disabled."""
        if args.state == "on":
            self.disable_category(DEPLOYMENTS, "Deployments are disabled during maintenance.")
        else:
            self.enable_category(DEPLOYMENTS)
        self.poutput(f"Maintenance is {args.state}.")

    # -- MCP: the server's own command -------------------------------------------------------------------------------------

    mcp_parser = Cmd2ArgumentParser(description="The MCP server which describes these commands.")
    mcp_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.with_argparser(mcp_parser)
    @cmd2.with_category(MCP)
    def do_mcp(self, args: argparse.Namespace) -> None:
        """The MCP server which describes these commands."""
        args.cmd2_subcommand_func(args)

    mcp_status_parser = Cmd2ArgumentParser(description="Say whether there is a server, and what it serves.")

    # Not mcp_status(), the usual name for the handler of "mcp status": that would replace the mixin's mcp_status().
    @cmd2.as_subcommand_to("mcp", "status", mcp_status_parser, help="say whether there is a server")
    def mcp_show_status(self, _: argparse.Namespace) -> None:
        """Print the server's status."""
        for line in self.mcp_status():
            self.poutput(line)


def main(argv: list[str] | None = None) -> int:
    """Run the fleet console, with the server unless --no-mcp is given. Returns the exit status of the program."""
    parser = argparse.ArgumentParser(
        description="A pretend fleet console which serves a description of its commands over MCP."
    )
    parser.add_argument("--mcp-port", type=int, default=DEFAULT_PORT, help=f"the port to serve on (default {DEFAULT_PORT})")
    parser.add_argument("--no-mcp", action="store_true", help="run without the server")
    args = parser.parse_args(argv)
    if not args.no_mcp:
        try:
            # mcp.server.mcpserver, which only version 2 of the SDK has, as the start asks for it: "mcp" alone lets
            # version 1 through, and the console would start without a server.
            importlib.import_module("mcp.server.mcpserver")
        except ImportError:
            # No application exists yet, so there is no cmd2 output method to use.
            sys.stderr.write(
                "This example needs version 2 of the MCP SDK: uv run --group examples examples/mcp_server.py "
                "(or pass --no-mcp to run without the server)\n"
            )
            return 1
    app = FleetConsole(mcp_port=None if args.no_mcp else args.mcp_port, allow_cli_args=False)
    return app.cmdloop()


if __name__ == "__main__":
    sys.exit(main())
