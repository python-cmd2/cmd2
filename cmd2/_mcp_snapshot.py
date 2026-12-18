"""Build a description of a cmd2 application's commands, and answer from it as the application's help would."""

import argparse
import copy
import inspect
import itertools
import json
import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cache, partial
from typing import TYPE_CHECKING, Any, NoReturn, TypeAlias, TypeVar, cast

from rich.console import Console

from . import utils
from .argparse_utils import Cmd2ArgumentParser
from .constants import INFINITY, MULTILINE_TERMINATOR
from .exceptions import Cmd2ShlexError
from .parsing import StatementParser, shlex_split
from .rich_utils import Cmd2HelpFormatter, HelpFormatterRenderable

if TYPE_CHECKING:
    from .cmd2 import Cmd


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


# The same four action classes which cmd2's tab completion treats as repeatable.
_REPEATABLE_ACTIONS = (
    argparse._AppendAction,
    argparse._AppendConstAction,
    argparse._CountAction,
    argparse._ExtendAction,
)


def _value_range(action: argparse.Action) -> tuple[int, int | None]:
    """Return the fewest and the most values an argument takes, with None for no most."""
    # cmd2 installs the range and completion accessors on argparse.Action at runtime.
    nargs_range: tuple[int, int | float] | None
    nargs_range = action.get_nargs_range()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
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


_JsonValue: TypeAlias = str | int | float | bool | list["_JsonValue"] | dict[str, "_JsonValue"] | None


def _plain_data(value: _JsonValue) -> _JsonValue:
    """Return plain data like the value, with every string (a dict's keys too) through plain_text()."""
    if isinstance(value, str):
        return plain_text(value)
    if isinstance(value, list):
        return [_plain_data(item) for item in value]
    if isinstance(value, dict):
        return {plain_text(key): _plain_data(item) for key, item in value.items()}
    return value


def _default_text(action: argparse.Action) -> str | None:
    """Return the default as text, or None where there is none worth stating: None, or an empty string or sequence.

    Plain data is written as JSON, so that a string is told from a number. NaN and an infinity, anywhere in the default,
    are not JSON, and neither is an object: such a default is written as its repr(), as a whole.
    """
    default = action.default
    if default is None or default is argparse.SUPPRESS:
        return None
    if isinstance(default, (str, list, tuple)) and len(default) == 0:
        return None
    try:
        return json.dumps(_plain_data(json.loads(json.dumps(default, allow_nan=False))), ensure_ascii=False)
    except (TypeError, ValueError):
        return plain_text(repr(default))


def _describe_type(action: argparse.Action) -> str | None:
    """Return the name of the argument's type callable, or its repr when it has no name."""
    if action.type is None:
        return None
    return plain_text(getattr(action.type, "__name__", None) or repr(action.type))


def _shown_name(action: argparse.Action) -> str:
    """Name an argument as help names it: an option by its flags, a positional by its metavar or its destination."""
    if action.option_strings:
        return plain_text(", ".join(action.option_strings))
    metavar = action.metavar
    if isinstance(metavar, tuple):
        metavar = " ".join(metavar)
    return plain_text(action.dest if metavar is None else metavar)


def argument_note(action: argparse.Action, listed: tuple[tuple[str, ...] | None, bool] | None = None) -> str | None:
    """Return one line which says what help leaves out about an argument, or None where help says it all.

    Usage and help already show an argument's flags, whether it is required, how many values it takes, and its choices
    where it has no metavar. They do not show choices which a metavar stands in for, that the application supplies or
    completes the values (a choices provider or a completer, neither of which is called), the type, the parser's
    default, or that an option may be repeated. A default or choices which the argument's own help text expands are left
    to that text.

    listed is what _listed_choices() returned for the action, where the caller has asked already.
    """
    help_text = action.help if isinstance(action.help, str) else ""
    choices, more_choices = _listed_choices(action.choices) if listed is None else listed
    parts = []
    if more_choices:
        parts.append("one of a fixed set of values which is not listed here")
    elif choices is not None and action.metavar is not None and "%(choices)" not in help_text:
        parts.append(f"one of {', '.join(choices)}")
    # cmd2 installs the completion accessors on argparse.Action at runtime, as it does get_nargs_range().
    if action.get_choices_provider() is not None:  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        parts.append("its values come from the application and are not listed here")
    elif action.get_completer() is not None:  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        parts.append("the prompt completes its values with Tab, and they are not listed here")
    type_name = _describe_type(action)
    if type_name is not None:
        parts.append(f"type {type_name}")
    default = _default_text(action)
    # A flag which takes no value (store_true, count) has a default which says nothing that usage does not.
    if default is not None and _value_range(action)[1] != 0 and "%(default)" not in help_text:
        parts.append(f"parser default {default}")
    if isinstance(action, _REPEATABLE_ACTIONS):
        parts.append("may be given more than once")
    if not parts:
        return None
    return f"{_shown_name(action)}: {'; '.join(parts)}"


# The most of an argument's choices which are listed. argparse checks a value against range(2**32) at once, but listing
# all of it would take minutes and gigabytes, on the main thread, before the first prompt.
MAX_CHOICES = 1000


def _listed_choices(choices: Iterable[object] | None) -> tuple[tuple[str, ...] | None, bool]:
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
class Subcommand:
    """One subcommand, as its parent lists it."""

    name: str
    typed: str  # append this spelling to the parent path to ask for its help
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
    notes: tuple[str, ...]  # one line for each argument about which usage and help leave something out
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
    # argparse accepts any formatter factory, including one bound to this parser.
    rendered.formatter_class = partial(_snapshot_formatter, parser)  # type: ignore[assignment]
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


def _snapshot_formatter(parser: Cmd2ArgumentParser, prog: str, **kwargs: Any) -> Cmd2HelpFormatter:
    """Build the configured formatter and render at a fixed width without changing the prompt or process environment."""
    factory = cast(type[Cmd2HelpFormatter], parser.formatter_class)  # type: ignore[redundant-cast]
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


@dataclass(frozen=True)
class _Reading:
    """How the prompt reads the words typed after a command's name, and gives them to its parser."""

    statements: StatementParser  # with the application's terminators, which is all that such a word depends on
    keeps_quotes: bool  # the command's preserve_quotes: argparse is given each word with its quotation marks

    def argument_for(self, word: str) -> str | None:
        """Return the argument argparse receives for a typed word, or None if the prompt splits it.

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
        """Return a spelling that the prompt reads as this subcommand name, or None if none exists.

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
    asked.error = _refuse  # type: ignore[method-assign]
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
        child: str = probe.parse_args(["--", "-x"]).child
    except argparse.ArgumentError:
        return False
    return child == "-x"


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
        display.set_nargs_range(None)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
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
    cannot. find_description() finds one by an alias through its parent.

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
    # argparse has no public way to list a parser's arguments.
    actions = [action for action in parser._actions if _is_described(action)]
    listed = {id(action): _listed_choices(action.choices) for action in actions}  # asked once: it reads the choices
    notes = [argument_note(action, listed[id(action)]) for action in actions]
    required, shown = _describe_subcommands(parser, reading, file_prefixes)
    omitted = [action for action in actions if listed[id(action)][1]]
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
            notes=tuple(note for note in notes if note is not None),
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
        return plain_text(utils.strip_doc_annotations(doc))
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
        notes=(),
        subcommands=(),
        subcommand_required=False,
        error=error,
    )


def _describe_command(app: "Cmd", name: str) -> tuple[Command, dict[str, Description], bool]:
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


def _failed_command(app: "Cmd", name: str, exc: Exception) -> tuple[Command, dict[str, Description]]:
    """Return a command which could not be described, still listed, with the reason."""
    try:
        func = app.get_command_func(name)
        category = plain_text(app.get_command_category(func)) if func is not None else ""
    except Exception:  # noqa: BLE001
        category = ""
    error = plain_text(f"This command could not be described: {type(exc).__name__}: {exc}")
    command = Command(name=plain_text(name), category=category, summary="", has_parser=False, subcommands=(), error=error)
    return command, {name: _unparsed_description(name, "", "", error)}


def build_snapshot(app: "Cmd", generation: int, leave_out: Collection[str] = ()) -> Snapshot:
    """Describe the whole application. Call it on the main thread only: it asks cmd2 for every command's parser."""
    commands: list[Command] = []
    descriptions: dict[str, Description] = {}
    quotes_kept: set[str] = set()
    sort_key = utils.DEFAULT_STR_SORT_KEY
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

    def by_name(item: tuple[str, object]) -> str:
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


class UnknownCommandError(LookupError):
    """No such command or subcommand. str() says what is missing and names what exists."""


class DescriptionUnavailableError(LookupError):
    """No description to answer from: none has been built yet, or a build failed. str() says which."""


def find_description(snapshot: Snapshot, command: str) -> Description:
    """Find a command or a subcommand, given its path as typed ("server tag add"), or raise UnknownCommandError.

    The path is split into words as the prompt splits a command line. The first is a command's name, which the prompt
    never takes quoted. Each word after it is a subcommand's name if the prompt would take it as that name: as it is
    served, or quoted.
    """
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
    return description


# The widest column of command names in the list of commands. A longer name pushes its own summary along.
_NAME_COLUMN = 24

# What an answer begins with, and an error ends with, while the description served is older than the last attempt to build one.
OUT_OF_DATE = "The description is out of date: "


def _listed_command(command: Command, width: int) -> str:
    """Return a command's line in the list of commands: its name, its summary, and what the summary does not say."""
    if command.error is not None:
        words = [command.error]
    else:
        words = [command.summary] if command.summary else []
        if command.subcommands:
            words.append(f"(subcommands: {', '.join(command.subcommands)})")
        if not command.has_parser:
            words.append("(free-form arguments)")
    return f"  {command.name:<{width}}  {' '.join(words)}".rstrip()


def _pairs(heading: str, pairs: Iterable[tuple[str, str]]) -> list[str]:
    """Return a heading and one "name = value" line for each pair, or nothing where there are none."""
    lines = [f"  {name} = {value}" for name, value in pairs]
    return [f"{heading}\n" + "\n".join(lines)] if lines else []


def _overview(snapshot: Snapshot) -> str:
    """Return what help with no command answers: the commands, what else can be typed, and how a line is read."""
    width = min(max((len(command.name) for command in snapshot.commands), default=0), _NAME_COLUMN)
    heading = (
        "Commands, by help category. For the usage and help of one, ask for it by name. Ask for a subcommand by its "
        'path, such as "server add".'
    )
    sections = [heading]
    sections.extend(
        "\n".join([category.name, *(_listed_command(command, width) for command in category.commands)])
        for category in snapshot.categories
    )
    if snapshot.help_topics:
        sections.append(f"Help topics which are not commands: {', '.join(snapshot.help_topics)}")
    sections.extend(_pairs("Shortcuts:", ((each.shortcut, each.command) for each in snapshot.shortcuts)))
    sections.extend(_pairs("Aliases:", ((each.name, each.value) for each in snapshot.aliases)))
    macros = []
    for macro in snapshot.macros:
        count = macro.minimum_arg_count
        takes = f" (at least {count} argument{'' if count == 1 else 's'})" if count else ""
        macros.append((macro.name, f"{macro.value}{takes}"))
    sections.extend(_pairs("Macros:", macros))
    typing = snapshot.typing
    rules = ["Typing a command line:"]
    ends = f", or at a terminator: {' '.join(typing.terminators)}" if typing.terminators else ""
    rules.append(f"  A command ends at the end of its line{ends}")
    if typing.multiline_commands:
        rules.append(f"  These commands go on over several lines, until a terminator: {', '.join(typing.multiline_commands)}")
    if typing.allow_redirection:
        rules.append('  Output can be redirected: "> file", ">> file" and "| shell command".')
    else:
        rules.append("  Output redirection is turned off.")
    sections.append("\n".join(rules))
    return "\n\n".join(sections)


def _command_help(description: Description) -> str:
    """Return what help answers for one command: its help, then what the help leaves out."""
    if description.error is not None:
        return description.error
    sections = [description.help or f'"{description.path}" has no help text.']
    if not description.has_parser:
        sections.append("It has no argument parser: everything typed after its name is given to it as text.")
    if description.notes:
        sections.append("\n".join(["What the help above does not show:", *(f"  {note}" for note in description.notes)]))
    if description.subcommands:
        typed = [subcommand.typed for subcommand in description.subcommands]
        required = " One of them is required." if description.subcommand_required else ""
        sections.append(
            f"Subcommands, as typed: {', '.join(typed)}.{required} "
            f'For the help of one, ask for its path, such as "{description.path} {typed[0]}".'
        )
    return "\n\n".join(sections)


def answer_help(snapshot: Snapshot, command: str = "") -> str:
    """Answer as the application's help command would, in plain text, from the snapshot alone.

    With no command, list the commands by category, in the order help shows them, then the help topics which are not
    commands, the shortcuts, aliases and macros, and the rules for typing a command line. With a command, or a
    subcommand by its path as typed ("server tag add"), return its usage and help, then what they leave out: see
    argument_note(), and Subcommand.typed.

    An answer from a snapshot which is out of date says so first. Raise UnknownCommandError for a path which names no
    command, and DescriptionUnavailableError, which says why, where the snapshot holds no description.
    """
    if snapshot.error is not None:
        raise DescriptionUnavailableError(f"No command can be described: {snapshot.error}")
    text = _command_help(find_description(snapshot, command)) if command.strip() else _overview(snapshot)
    if snapshot.stale_reason is not None:
        return f"{OUT_OF_DATE}{snapshot.stale_reason}\n\n{text}"
    return text
