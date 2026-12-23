"""Build a description of a cmd2 application's commands, and answer from it as the application's help would."""

import argparse
import contextlib
import copy
import inspect
import itertools
import json
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar, cast

from rich.console import Console
from rich.text import Text

from . import string_utils as su
from . import utils
from .argparse_utils import Cmd2ArgumentParser
from .constants import HELP_FUNC_PREFIX
from .parsing import shlex_split
from .rich_utils import Cmd2HelpFormatter

if TYPE_CHECKING:
    from .cmd2 import Cmd

    _SubcommandsAction: TypeAlias = argparse._SubParsersAction[Cmd2ArgumentParser]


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


def _is_plain_flag(action: argparse.Action) -> bool:
    """Return whether an option is simply off, or not counted, unless it is given, so that its default says nothing."""
    if isinstance(action, argparse._StoreConstAction):  # store_true and store_false are two of these
        return isinstance(action.const, bool) and action.default is (not action.const)
    return isinstance(action, argparse._CountAction) and action.default == 0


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
    # cmd2 installs the completion accessors on argparse.Action at runtime.
    if action.get_choices_provider() is not None:  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        parts.append("its values come from the application and are not listed here")
    elif action.get_completer() is not None:  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        parts.append("the prompt completes its values with Tab, and they are not listed here")
    type_name = _describe_type(action)
    if type_name is not None:
        parts.append(f"type {type_name}")
    default = _default_text(action)
    if default is not None and not _is_plain_flag(action) and "%(default)" not in help_text:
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
    what argparse checks each value against. Nor are those which cannot be iterated: argparse needs only "in".
    """
    if choices is None:
        return None, False
    try:
        iterator = iter(choices)
    except TypeError:
        return None, True
    if iterator is choices:
        return None, True
    first = list(itertools.islice(iterator, MAX_CHOICES + 1))
    return tuple(plain_text(str(choice)) for choice in first[:MAX_CHOICES]), len(first) > MAX_CHOICES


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
    help: str
    has_parser: bool  # False: the arguments are free-form text
    notes: tuple[str, ...]  # one line for each thing which help leaves out
    subcommands: tuple[Subcommand, ...]
    subcommand_required: bool
    error: str | None  # why it could not be described; else None
    fingerprint: int = field(default=0, compare=False)  # of what the help was rendered from: see _fingerprint()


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
    """Return the first line of a string or a Rich renderable as plain text, passing over those with no letter or digit."""
    for line in plain_text(value).splitlines():
        if any(character.isalnum() for character in line):
            return line.strip()
    return ""


def _formatted(parser: Cmd2ArgumentParser, text: Any) -> str:
    """Return a description or an epilog as the parser's help shows it."""
    formatter = _snapshot_formatter(parser, parser.prog)
    formatter.add_text(text)
    return formatter.format_help()


def _parser_summary(parser: Cmd2ArgumentParser, prog: str) -> str:
    """Return the first line of the description as text, with prog where it has a placeholder for the name of the command."""
    description = parser.description
    if description is None:
        return ""
    if not isinstance(description, str):
        return _first_line(_formatted(parser, description))  # only the parser's formatter can render all of these
    # argparse expands no other description, so a "%" elsewhere is only that.
    return _first_line(description % {"prog": prog} if "%(prog)" in description else description)


def _is_described(action: argparse.Action) -> bool:
    """Return whether the action is an argument of the command, not the help, the subcommands or a hidden one."""
    if isinstance(action, (argparse._HelpAction, argparse._SubParsersAction)):
        return False
    return action.help != argparse.SUPPRESS


def _shown_subcommands(action: "_SubcommandsAction") -> list[list[str]]:
    """Return the name of each subcommand, followed by its aliases, without those which help=argparse.SUPPRESS hides."""
    if action.help == argparse.SUPPRESS:
        return []
    # argparse keeps the help a subcommand was added with in a pseudo action, named for the subcommand.
    hidden = {pseudo.dest for pseudo in action._choices_actions if pseudo.help == argparse.SUPPRESS}
    names: dict[int, list[str]] = {}
    for name, child in action.choices.items():
        names.setdefault(id(child), []).append(name)
    return [each for each in names.values() if each[0] not in hidden]


# What _listed_choices() returned for each action of a parser, by the id of the action.
_Listed: TypeAlias = Mapping[int, tuple[tuple[str, ...] | None, bool]]


def _display_copy(parser: Cmd2ArgumentParser, listed: _Listed) -> Cmd2ArgumentParser:
    """Return a copy of the parser to render help from. The parser itself, which the prompt uses, is never changed.

    Its help leaves out two things which argparse would show or read. One is a hidden subcommand, which argparse lists
    with ==SUPPRESS== for its help. The other is a very long list of choices, such as range(2**32), which would take
    minutes to write out, or choices which are an iterator, which would be used up.
    """
    replaced: dict[int, argparse.Action] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            shown = {name for names in _shown_subcommands(action) for name in names}
            if len(shown) < len(action.choices):
                fewer = replaced[id(action)] = copy.copy(action)
                fewer.choices = {name: child for name, child in action.choices.items() if name in shown}
                fewer._choices_actions = [pseudo for pseudo in action._choices_actions if pseudo.dest in shown]
        elif listed[id(action)][1]:
            unlisted = replaced[id(action)] = copy.copy(action)
            unlisted.choices = ("(choices omitted)",)  # shown where the argument's help asks for %(choices)s
            if unlisted.metavar is None:
                unlisted.metavar = action.dest.upper() if action.option_strings else action.dest
    display = copy.copy(parser)
    display.formatter_class = partial(_snapshot_formatter, parser)  # type: ignore[assignment]
    if replaced:
        display._actions = [replaced.get(id(action), action) for action in parser._actions]
        display._action_groups = [_with_replaced(group, replaced) for group in parser._action_groups]
        display._mutually_exclusive_groups = [_with_replaced(group, replaced) for group in parser._mutually_exclusive_groups]
    return display


_Group = TypeVar("_Group", bound=argparse._ArgumentGroup)


def _with_replaced(group: _Group, replaced: Mapping[int, argparse.Action]) -> _Group:
    """Return a copy of an argument group which holds the replacement of each action replaced."""
    display = copy.copy(group)
    display._group_actions = [replaced.get(id(action), action) for action in group._group_actions]
    return display


def _built_usage(display: Cmd2ArgumentParser) -> str:
    """Return the usage which argparse builds from the arguments, on one line, whatever usage the application gave."""
    formatter = display.formatter_class(prog=display.prog)
    formatter.add_usage(None, display._actions, display._mutually_exclusive_groups, prefix="")
    return " ".join(plain_text(formatter.format_help()).split())


def _required_options(parser: Cmd2ArgumentParser) -> str:
    """Name the options which must always be given, or "" where there are none. A hidden one is not named.

    A positional is named only where it can be given instead of an option.
    """
    options = [action for action in parser._actions if action.option_strings and _is_described(action)]
    needed = [_shown_name(action) for action in options if action.required]
    for group in parser._mutually_exclusive_groups:
        names = [_shown_name(action) for action in group._group_actions if _is_described(action)]
        if group.required and any(action in options for action in group._group_actions):
            needed.append(names[0] if len(names) == 1 else f"one of {' | '.join(names)}")
    return "; ".join(needed)


def _fingerprint(parser: Cmd2ArgumentParser, listed: _Listed, *given: object) -> int:
    """Return a hash of what a description is made from, by which a rebuild knows that it can use the last one again.

    Rendering help is nearly all of the work of a rebuild, and few commands change a parser.
    """

    def shown(text: object) -> object:
        # The repr() of a string or a Text shows all of it. That of a table, say, does not show a row added to it.
        return text if text is None or isinstance(text, (str, Text)) else _formatted(parser, text)

    actions = [{**vars(action), "choices": listed[id(action)]} for action in parser._actions]
    # Help may show the str() of a default, which can change where its repr() does not.
    defaults = [str(action.default) for action in parser._actions]
    groups = [(group.title, shown(group.description), len(group._group_actions)) for group in parser._action_groups]
    exclusive = [(group.required, len(group._group_actions)) for group in parser._mutually_exclusive_groups]
    texts = (parser.usage, shown(parser.description), shown(parser.epilog), parser.formatter_class)
    return hash(repr((given, texts, groups, exclusive, actions, defaults)))


def _render_description(
    parser: Cmd2ArgumentParser, path: str, summary: str, prog: str, above: tuple[str, ...], listed: _Listed, fingerprint: int
) -> Description:
    """Render the help of one command or subcommand, and note what it leaves out."""
    display = _display_copy(parser, listed)
    display.prog = prog
    notes = list(above)
    if parser.usage is not None:
        # Only usage says which arguments are required, how many values each takes, and which exclude each other. One
        # which the application wrote may not.
        notes.append(f"usage as the parser reads it: {_built_usage(display)}")
    described = [action for action in parser._actions if _is_described(action)]
    notes.extend(note for action in described if (note := argument_note(action, listed[id(action)])) is not None)
    subcommands: list[Subcommand] = []
    required = False
    action = next((each for each in parser._actions if isinstance(each, argparse._SubParsersAction)), None)
    if action is not None:
        required = bool(action.required)
        helps = {pseudo.dest: pseudo.help for pseudo in action._choices_actions}
        for name, *aliases in _shown_subcommands(action):
            line = _first_line(helps.get(name))
            if not line:
                with contextlib.suppress(Exception):  # describe_parser() reports it for the subcommand itself
                    line = _parser_summary(action.choices[name], action.choices[name].prog)
            subcommands.append(Subcommand(name=plain_text(name), aliases=tuple(map(plain_text, aliases)), summary=line))
    return Description(
        path=path,
        summary=summary,
        help=plain_text(display.format_help()).rstrip(),
        has_parser=True,
        notes=tuple(notes),
        subcommands=tuple(subcommands),
        subcommand_required=required,
        error=None,
        fingerprint=fingerprint,
    )


def describe_parser(
    parser: Cmd2ArgumentParser,
    path: str,
    summary: str,
    previous: Mapping[str, Description] | None = None,
    *,
    prog: str | None = None,
    above: tuple[str, ...] = (),
) -> dict[str, Description]:
    """Describe a parser under its path, and every subcommand under it at every depth under its own path.

    The help of each is what its own parser prints, at a fixed width. A subcommand is there once, by its name:
    find_description() finds one by an alias through its parent.

    :param parser: the parser of the command or subcommand
    :param path: the words which are typed for it, such as "server tag add"
    :param summary: its description in one line
    :param previous: the descriptions of the last build, by path. One whose parser has not changed since is used again.
    :param prog: how its usage names it. By default its path: cmd2 gives a command which is another's function under a
                 second name, as do_orate = do_speak makes it, the other's parser, prog and all.
    :param above: notes about the parsers above this one, for its own description
    """
    prog = path if prog is None else prog
    listed = {id(action): _listed_choices(action.choices) for action in parser._actions}
    fingerprint = _fingerprint(parser, listed, path, summary, prog, above)
    description = previous.get(path) if previous is not None else None
    if description is None or description.fingerprint != fingerprint:
        description = _render_description(parser, path, summary, prog, above, listed, fingerprint)
    result = {path: description}
    if not description.subcommands:
        return result
    children = {plain_text(name): child for name, child in parser.get_subparsers_action().choices.items()}
    needed = _required_options(parser)
    for subcommand in description.subcommands:
        name, child = subcommand.name, children[subcommand.name]
        named_after_parent = child.prog.startswith(f"{parser.prog} ")
        child_prog = prog + child.prog.removeprefix(parser.prog) if named_after_parent else child.prog
        note = (f'"{path}" has required options, which go before "{name}": {needed}',) if needed else ()
        child_path = f"{path} {name}"
        try:
            found = describe_parser(child, child_path, subcommand.summary, previous, prog=child_prog, above=above + note)
        except Exception as exc:  # noqa: BLE001 - one subcommand's failure is its own
            found = {child_path: _unparsed_description(child_path, subcommand.summary, "", _why_not(exc))}
        result.update(found)
    return result


@dataclass(frozen=True)
class Command:
    """One command, as the list of commands shows it."""

    name: str
    category: str
    summary: str
    has_parser: bool
    subcommands: tuple[str, ...]  # the names of its first level of subcommands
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
    error: str | None  # why the whole build failed; else None
    stale_reason: str | None = None  # latest rebuild failure when serving a previous successful build


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _command_summary(name: str, doc: str | None, parser: Cmd2ArgumentParser | None) -> str:
    """Return a command's one-line description: the first block of its docstring, else its parser's description."""
    if doc:
        # What "help -v" shows.
        return plain_text(utils.strip_doc_annotations(doc))
    if parser is not None:
        return _parser_summary(parser, name)
    return ""


def _unparsed_description(path: str, summary: str, help_text: str, error: str | None) -> Description:
    """Return the description of a command which has no parser, or which could not be described."""
    return Description(
        path=path,
        summary=summary,
        help=help_text,
        has_parser=False,
        notes=(),
        subcommands=(),
        subcommand_required=False,
        error=error,
    )


def _own_help(name: str) -> str:
    """Say where to read what a help function of the application prints. It is not called: it may do anything."""
    return f'The application prints its own help for it. To read that, type "help {name}" at the prompt.'


def _describe_command(app: "Cmd", name: str, previous: Mapping[str, Description]) -> tuple[Command, dict[str, Description]]:
    """Describe one command. Raise whatever cmd2 raises when it cannot be done."""
    func = app.get_command_func(name)
    if func is None:
        raise LookupError("cmd2 has no function for the command")
    category = plain_text(app.get_command_category(func))
    parser = app.command_parsers.to_describe(func)
    summary = _command_summary(name, func.__doc__, parser)
    if parser is None:
        text = plain_text(inspect.cleandoc(func.__doc__)) if func.__doc__ else ""
        if hasattr(app, HELP_FUNC_PREFIX + name):
            text = f"{text}\n\n{_own_help(name)}".lstrip()
        descriptions = {name: _unparsed_description(name, summary, text, None)}
    else:
        descriptions = describe_parser(parser, name, summary, previous)
    top = descriptions[name]
    command = Command(
        name=plain_text(name),
        category=category,
        summary=summary,
        has_parser=top.has_parser,
        subcommands=tuple(subcommand.name for subcommand in top.subcommands),
        error=None,
    )
    return command, descriptions


def _why_not(exc: Exception) -> str:
    """Return the error of a command or a subcommand which could not be described."""
    return plain_text(f"This command could not be described: {type(exc).__name__}: {exc}")


def _failed_command(app: "Cmd", name: str, exc: Exception) -> tuple[Command, dict[str, Description]]:
    """Return a command which could not be described, still listed, with the reason."""
    try:
        func = app.get_command_func(name)
        category = plain_text(app.get_command_category(func)) if func is not None else ""
    except Exception:  # noqa: BLE001
        category = ""
    error = _why_not(exc)
    command = Command(name=plain_text(name), category=category, summary="", has_parser=False, subcommands=(), error=error)
    return command, {name: _unparsed_description(name, "", "", error)}


def build_snapshot(
    app: "Cmd", generation: int, leave_out: Collection[str] = (), previous: Mapping[str, Description] | None = None
) -> Snapshot:
    """Describe the whole application. Call it on the main thread only: it asks cmd2 for every command's parser.

    previous holds the descriptions of the last build. The help of a command whose parser has not changed since is taken
    from there, since rendering it is nearly all of the work.
    """
    commands: list[Command] = []
    descriptions: dict[str, Description] = {}
    sort_key = utils.DEFAULT_STR_SORT_KEY
    visible = sorted(app.get_visible_commands(), key=sort_key)
    included = [name for name in visible if name not in leave_out]
    by_category: dict[str, list[Command]] = {}
    for name in included:
        try:
            command, found = _describe_command(app, name, previous or {})
        except Exception as exc:  # noqa: BLE001 - one command's failure is its own
            command, found = _failed_command(app, name, exc)
        commands.append(command)
        by_category.setdefault(command.category, []).append(command)
        descriptions.update(found)
    parser = app.statement_parser
    topics = sorted((topic for topic in app.get_help_topics() if topic not in visible), key=sort_key)

    typeable = {*included, *app.aliases, *app.macros}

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
            Shortcut(plain_text(shortcut), plain_text(command))
            for shortcut, command in sorted(parser.shortcuts, key=by_name)
            if command.partition(" ")[0] in typeable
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
        error=plain_text(error),
    )


class UnknownCommandError(LookupError):
    """No such command or subcommand. str() says what is missing and names what exists."""


class DescriptionUnavailableError(LookupError):
    """No description to answer from: none has been built yet, or a build failed. str() says which."""


def find_description(snapshot: Snapshot, command: str) -> Description:
    """Find a command or a subcommand, given its path as typed ("server tag add"), or raise UnknownCommandError.

    Each word after the first is a subcommand of the one before it, by its name or by an alias. A word may be quoted.
    """
    try:
        words = [su.strip_quotes(word) for word in shlex_split(command)]
    except ValueError as error:  # a quotation which is never closed
        raise UnknownCommandError(f'"{command.strip()}" cannot be split into words as the prompt would: {error}.') from error
    path = " ".join(words)
    description = snapshot.descriptions.get(words[0]) if words else None
    if description is None:
        names = ", ".join(listed.name for listed in snapshot.commands)
        raise UnknownCommandError(f'There is no command "{path}". The commands are: {names}.')
    # The walk stops at the first word which is not a subcommand, and says what could have been there.
    for word in words[1:]:
        if description.error is not None:
            break  # what its subcommands are is not known, and the error says why
        found = next((each for each in description.subcommands if word in (each.name, *each.aliases)), None)
        if found is None:
            names = ", ".join(each.name for each in description.subcommands)
            if names:
                raise UnknownCommandError(f'There is no subcommand "{path}". "{description.path}" has: {names}.')
            raise UnknownCommandError(f'There is no subcommand "{path}": "{description.path}" has no subcommands.')
        description = snapshot.descriptions[f"{description.path} {found.name}"]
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
    # A summary may have several lines, as may an error. A line which was not indented would read as a category.
    return f"  {command.name:<{width}}  {' '.join(' '.join(words).split())}".rstrip()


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
        until = "a terminator or a blank line" if typing.terminators else "a blank line"
        rules.append(f"  These commands go on over several lines, until {until}: {', '.join(typing.multiline_commands)}")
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
        names = [subcommand.name for subcommand in description.subcommands]
        required = " One of them is required." if description.subcommand_required else ""
        sections.append(
            f"Subcommands: {', '.join(names)}.{required} "
            f'For the help of one, ask for its path, such as "{description.path} {names[0]}".'
        )
    return "\n\n".join(sections)


def answer_help(snapshot: Snapshot, command: str = "") -> str:
    """Answer as the application's help command would, in plain text, from the snapshot alone.

    With no command, list the commands by category, in the order help shows them, then the help topics which are not
    commands, the shortcuts, aliases and macros, and the rules for typing a command line. With a command, or a
    subcommand by its path as typed ("server tag add"), return its help, then what help leaves out: see Description.notes.
    With a help topic, say how the person can read it.

    An answer from a snapshot which is out of date says so first. Raise UnknownCommandError for a path which names no
    command, and DescriptionUnavailableError, which says why, where the snapshot holds no description.
    """
    if snapshot.error is not None:
        raise DescriptionUnavailableError(f"No command can be described: {snapshot.error}")
    asked = command.strip()
    if not asked:
        text = _overview(snapshot)
    elif asked in snapshot.help_topics:
        text = f'"{asked}" is a help topic, not a command. {_own_help(asked)}'
    else:
        text = _command_help(find_description(snapshot, command))
    if snapshot.stale_reason is not None:
        return f"{OUT_OF_DATE}{snapshot.stale_reason}\n\n{text}"
    return text
