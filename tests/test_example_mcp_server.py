"""Tests of the MCP server example, examples/mcp_server.py."""

import argparse
import dataclasses
import functools
import importlib.util
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from rich.console import Group
from rich.text import Text

import cmd2
from cmd2 import rich_utils as ru

from .conftest import with_ansi_style

EXAMPLE = Path(__file__).parent.parent / "examples" / "mcp_server.py"
MODULE_NAME = "cmd2_example_mcp_server"


def _load_example() -> ModuleType:
    """Load the example once for the process. Two copies would be two owners of the logging changes."""
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    spec = importlib.util.spec_from_file_location(MODULE_NAME, EXAMPLE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module  # before it runs, or its dataclasses cannot find their module
    spec.loader.exec_module(module)
    return module


ex = _load_example()


def assert_plain(value: object) -> None:
    """Fail if any string anywhere in the value holds an escape or another control character."""
    text = repr(dataclasses.asdict(value)) if dataclasses.is_dataclass(value) else repr(value)
    assert "\\x1b" not in text
    assert not re.search(r"\\x(0[0-8bcef]|1[0-9a-f]|7f|[89][0-9a-f])", text)


def test_importing_the_example_does_not_import_the_sdk() -> None:
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('m', {str(EXAMPLE)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules['m'] = module\n"
        "spec.loader.exec_module(module)\n"
        "assert not {'mcp', 'uvicorn', 'starlette', 'pydantic'} & set(sys.modules)\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_plain_text() -> None:
    styled = "\x1b[1mbold\x1b[0m \x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\"
    assert ex.plain_text(styled) == "bold link"
    assert ex.plain_text(None) == ""
    assert ex.plain_text("\x9b31mred\x9b0m") == "red"  # 8-bit CSI
    assert ex.plain_text("\x9d8;;https://example.com\x07link\x9d8;;\x07") == "link"  # 8-bit OSC, ended by BEL
    assert ex.plain_text("\x9d8;;https://example.com\x9clink\x9d8;;\x9c") == "link"  # 8-bit OSC, ended by ST
    assert ex.plain_text("a\x85b\x80c\x9fd") == "abcd"  # lone C1 characters
    rendered = ex.plain_text(Group(Text("one", style="bold red"), "two"))
    assert "one" in rendered
    assert "two" in rendered
    assert_plain(rendered)


def _argument(*flags: str, **kwargs: Any) -> Any:
    parser = cmd2.Cmd2ArgumentParser()
    return ex.describe_argument(parser.add_argument(*flags, **kwargs))


@pytest.mark.parametrize(
    ("flags", "kwargs", "low", "high", "rest", "required"),
    [
        (("name",), {}, 1, 1, False, True),
        (("name",), {"nargs": "?"}, 0, 1, False, False),
        (("names",), {"nargs": "*"}, 0, None, False, False),
        (("names",), {"nargs": "+"}, 1, None, False, True),
        (("pair",), {"nargs": 2}, 2, 2, False, True),
        (("names",), {"nargs": (1, 3)}, 1, 3, False, True),
        (("names",), {"nargs": (2,)}, 2, None, False, True),
        (("rest",), {"nargs": argparse.REMAINDER}, 0, None, True, False),
        (("--dry-run",), {"action": "store_true"}, 0, 0, False, False),
        (("--version",), {"required": True}, 1, 1, False, True),
        (("--env",), {}, 1, 1, False, False),
    ],
)
def test_argument_values(flags, kwargs, low, high, rest, required) -> None:
    argument = _argument(*flags, **kwargs)
    assert (argument.min_values, argument.max_values) == (low, high)
    assert argument.takes_rest_of_line is rest
    assert argument.required is required


def test_argument_names_flags_type_and_default() -> None:
    argument = _argument("-n", "--lines", type=int, default=10, metavar="COUNT", help="how many")
    assert (argument.name, argument.metavar, argument.flags) == ("lines", "COUNT", ("-n", "--lines"))
    assert (argument.type, argument.default, argument.help) == ("int", 10, "how many")
    assert _argument("name").flags == ()
    assert _argument("name").default is None  # none worth stating
    assert _argument("pair", nargs=2, metavar=("A", "B")).metavar == "A B"


def test_argument_default_which_json_cannot_hold() -> None:
    assert _argument("--out", default=Path("out")).default == repr(Path("out"))


def test_argument_default_is_a_copy_which_later_changes_do_not_reach() -> None:
    default = {"tags": ["a", "\x1b[31mred\x1b[0m"]}
    argument = _argument("--meta", default=default)
    default["tags"].append("later")
    assert argument.default == {"tags": ["a", "red"]}
    assert_plain(argument)


def test_argument_choices_are_strings() -> None:
    assert _argument("--env", choices=["dev", "staging", "prod"]).choices == ("dev", "staging", "prod")
    assert _argument("--count", type=int, choices=[1, 2]).choices == ("1", "2")
    assert _argument("--env").choices is None


def test_argument_dynamic_choices_are_flagged_and_never_called() -> None:
    def provider(_: cmd2.Cmd) -> list[str]:
        raise AssertionError("the provider was called")

    assert _argument("server", choices_provider=provider).dynamic_choices is True
    assert _argument("path", completer=cmd2.Cmd.path_complete).dynamic_choices is True
    assert _argument("server").dynamic_choices is False


@pytest.mark.parametrize(
    "kwargs",
    [{"action": "append"}, {"action": "append_const", "const": 1}, {"action": "count"}, {"action": "extend", "nargs": "+"}],
)
def test_argument_repeatable(kwargs) -> None:
    assert _argument("--tag", **kwargs).repeatable is True
    assert _argument("--one").repeatable is False


def test_argument_of_an_awkward_shape() -> None:  # Review Focus 5
    partial = _argument("--mask", type=functools.partial(int, base=16))
    assert isinstance(partial.type, str)
    assert partial.type
    styled = _argument("--color", choices=["\x1b[31mred\x1b[0m"], default="\x1b[31mred\x1b[0m", help="\x1b[1mpick\x1b[0m")
    assert styled.choices == ("red",)  # Review Focus 3
    assert styled.default == "red"
    assert styled.help == "pick"
    assert_plain(styled)


class ParserApp(cmd2.Cmd):
    """An application whose commands exercise describe_parser()."""

    server_parser = cmd2.Cmd2ArgumentParser(description="Manage servers.")
    server_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.with_argparser(server_parser)
    def do_server(self, ns: argparse.Namespace) -> None:
        ns.cmd2_subcommand_func(ns)

    server_list_parser = cmd2.Cmd2ArgumentParser(description="List the servers.")

    @cmd2.as_subcommand_to("server", "list", server_list_parser, help="List the servers.", aliases=["ls"])
    def server_list(self, _: argparse.Namespace) -> None:
        pass

    server_add_parser = cmd2.Cmd2ArgumentParser()
    server_add_parser.add_argument("name")

    @cmd2.as_subcommand_to("server", "add", server_add_parser, help="Add a server.")
    def server_add(self, _: argparse.Namespace) -> None:
        pass

    server_tag_parser = cmd2.Cmd2ArgumentParser()
    server_tag_parser.add_subparsers(title="subcommands")

    @cmd2.as_subcommand_to("server", "tag", server_tag_parser, help="Change a server's tags.")
    def server_tag(self, ns: argparse.Namespace) -> None:
        ns.cmd2_subcommand_func(ns)

    server_tag_add_parser = cmd2.Cmd2ArgumentParser()
    server_tag_add_parser.add_argument("name")
    server_tag_add_parser.add_argument("tag", nargs="+")

    @cmd2.as_subcommand_to("server tag", "add", server_tag_add_parser, help="Add tags.")
    def server_tag_add(self, _: argparse.Namespace) -> None:
        pass

    server_tag_remove_parser = cmd2.Cmd2ArgumentParser()
    server_tag_remove_parser.add_argument("name")

    @cmd2.as_subcommand_to("server tag", "remove", server_tag_remove_parser, help="Remove tags.")
    def server_tag_remove(self, _: argparse.Namespace) -> None:
        pass

    logs_parser = cmd2.Cmd2ArgumentParser()
    logs_parser.add_argument("service")
    logs_group = logs_parser.add_mutually_exclusive_group()
    logs_group.add_argument("--follow", action="store_true")
    logs_group.add_argument("--since")

    @cmd2.with_argparser(logs_parser)
    def do_logs(self, _: argparse.Namespace) -> None:
        pass

    pick_parser = cmd2.Cmd2ArgumentParser()
    pick_group = pick_parser.add_mutually_exclusive_group(required=True)
    pick_group.add_argument("--first", action="store_true")
    pick_group.add_argument("--last", action="store_true")

    @cmd2.with_argparser(pick_parser)
    def do_pick(self, _: argparse.Namespace) -> None:
        pass

    quiet_parser = cmd2.Cmd2ArgumentParser()
    quiet_parser.add_argument("visible")
    quiet_parser.add_argument("--internal", help=argparse.SUPPRESS)

    @cmd2.with_argparser(quiet_parser)
    def do_quiet(self, _: argparse.Namespace) -> None:
        pass

    rich_parser = cmd2.Cmd2ArgumentParser(description=Group(Text("Rich description.", style="bold"), "Second line."))

    @cmd2.with_argparser(rich_parser)
    def do_rich(self, _: argparse.Namespace) -> None:
        pass


def _descriptions(app: cmd2.Cmd, command: str) -> dict[str, Any]:
    func = app.get_command_func(command)
    assert func is not None
    parser = app.command_parsers.get(func)
    assert parser is not None
    return ex.describe_parser(parser, command, "a summary")


def test_parser_subcommands_three_deep_by_path() -> None:
    found = _descriptions(ParserApp(), "server")
    assert set(found) == {
        "server",
        "server list",
        "server ls",
        "server add",
        "server tag",
        "server tag add",
        "server tag remove",
    }
    assert found["server ls"] is found["server list"]
    assert found["server list"].path == "server list"
    assert [argument.name for argument in found["server tag add"].arguments] == ["name", "tag"]  # no -h
    assert found["server"].summary == "a summary"
    assert found["server tag"].summary == "Change a server's tags."


def test_parser_names_its_subcommands_and_says_whether_one_is_required() -> None:
    found = _descriptions(ParserApp(), "server")
    by_name = {subcommand.name: subcommand for subcommand in found["server"].subcommands}
    assert set(by_name) == {"list", "add", "tag"}
    assert by_name["list"].aliases == ("ls",)
    assert by_name["list"].summary == "List the servers."
    assert found["server"].subcommand_required is True
    assert found["server tag"].subcommand_required is False
    assert found["server add"].subcommands == ()


def test_parser_exclusive_groups() -> None:
    logs = _descriptions(ParserApp(), "logs")["logs"]
    assert logs.exclusive_groups == (ex.ExclusiveGroup(arguments=("follow", "since"), required=False),)
    pick = _descriptions(ParserApp(), "pick")["pick"]
    assert pick.exclusive_groups == (ex.ExclusiveGroup(arguments=("first", "last"), required=True),)


def test_parser_leaves_out_a_suppressed_argument() -> None:
    quiet = _descriptions(ParserApp(), "quiet")["quiet"]
    assert [argument.name for argument in quiet.arguments] == ["visible"]


def test_parser_usage_and_help_are_plain_text() -> None:
    add = _descriptions(ParserApp(), "server")["server tag add"]
    assert "server tag add" in add.usage
    assert "tag" in add.help.lower()
    assert (add.has_parser, add.error) == (True, None)


def test_parser_description_which_is_a_rich_renderable() -> None:
    rich = _descriptions(ParserApp(), "rich")["rich"]
    assert "Rich description." in rich.help
    assert "Second line." in rich.help
    assert_plain(rich)


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_parser_text_is_plain_when_styles_are_always_on() -> None:
    for description in _descriptions(ParserApp(), "server").values():
        assert_plain(description)


def test_parser_help_does_not_follow_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((40, 24)))
    narrow = _descriptions(ParserApp(), "logs")["logs"]
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((200, 24)))
    assert _descriptions(ParserApp(), "logs")["logs"] == narrow


def _raises_boom() -> cmd2.Cmd2ArgumentParser:
    raise RuntimeError("boom")


class SnapshotApp(ParserApp):
    """An application whose commands exercise build_snapshot()."""

    DEFAULT_CATEGORY = "Snapshot Commands"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hidden_commands.append("secret")

    def do_status(self, _: cmd2.Statement) -> None:
        """Show the status.

        Nothing is contacted.
        """

    @cmd2.with_argument_list
    def do_note(self, _: list[str]) -> None:
        """Keep a note."""

    def do_bare(self, _: cmd2.Statement) -> None:
        pass

    @cmd2.with_annotated
    def do_scale(self, service: str, replicas: int) -> None:
        pass

    def do_secret(self, _: cmd2.Statement) -> None:
        """A hidden command."""

    @cmd2.with_category("Gated")
    def do_gated(self, _: cmd2.Statement) -> None:
        """A command which is disabled and enabled."""

    @cmd2.with_argparser(_raises_boom)
    def do_broken(self, _: argparse.Namespace) -> None:
        pass

    def help_extra(self) -> None:
        pass

    def help_status(self) -> None:
        pass


def _names(snapshot: Any) -> set[str]:
    return {command.name for command in snapshot.commands}


def test_snapshot_describes_every_built_in_command_of_a_bare_application() -> None:
    app = cmd2.Cmd()
    snapshot = ex.build_snapshot(app, 1)
    assert snapshot.error is None
    assert _names(snapshot) == set(app.get_visible_commands())
    assert [command.name for command in snapshot.commands if command.error] == []
    assert {command.category for command in snapshot.commands} == {"Cmd2 Commands"}
    assert snapshot.descriptions["shell"].arguments[-1].takes_rest_of_line is True
    assert snapshot.descriptions["help"].arguments[-1].takes_rest_of_line is True
    assert snapshot.descriptions["alias"].subcommand_required is True
    assert snapshot.descriptions["history"].exclusive_groups != ()
    assert "alias create" in snapshot.descriptions


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_snapshot_holds_no_escape_character() -> None:
    app = SnapshotApp()
    app.onecmd_plus_hooks("alias create red echo \x1b[31mred\x1b[0m")  # Review Focus 3
    assert_plain(ex.build_snapshot(app, 1))
    assert_plain(ex.build_snapshot(cmd2.Cmd(), 1))


def test_snapshot_commands_with_no_parser() -> None:
    snapshot = ex.build_snapshot(SnapshotApp(), 1)
    status = snapshot.descriptions["status"]
    assert (status.has_parser, status.arguments, status.summary) == (False, (), "Show the status.")
    assert status.help == "Show the status.\n\nNothing is contacted."
    assert snapshot.descriptions["note"].has_parser is False
    bare = snapshot.descriptions["bare"]  # Review Focus 5
    assert (bare.summary, bare.help, bare.error) == ("", "", None)


def test_snapshot_annotated_command() -> None:
    scale = ex.build_snapshot(SnapshotApp(), 1).descriptions["scale"]
    assert [(argument.name, argument.type) for argument in scale.arguments] == [("service", None), ("replicas", "int")]


def test_snapshot_leaves_out_hidden_and_disabled_commands() -> None:
    app = SnapshotApp()
    app.disable_command("gated", "not now")
    snapshot = ex.build_snapshot(app, 1)
    assert not {"secret", "gated"} & _names(snapshot)
    assert "gated" not in snapshot.descriptions
    app.enable_command("gated")
    assert "gated" in _names(ex.build_snapshot(app, 2))


def test_snapshot_lists_a_command_which_cannot_be_described() -> None:
    snapshot = ex.build_snapshot(SnapshotApp(), 1)
    broken = next(command for command in snapshot.commands if command.name == "broken")
    assert "boom" in broken.error
    assert broken.category == "Snapshot Commands"
    assert "boom" in snapshot.descriptions["broken"].error
    assert snapshot.error is None
    assert snapshot.descriptions["status"].error is None


def test_snapshot_summary_from_a_rich_description_when_there_is_no_docstring() -> None:
    assert ex.build_snapshot(SnapshotApp(), 1).descriptions["rich"].summary == "Rich description."


def test_snapshot_leaves_out_the_commands_it_is_told_to() -> None:
    snapshot = ex.build_snapshot(SnapshotApp(), 1, leave_out={"shell", "broken"})
    assert not {"shell", "broken"} & _names(snapshot)
    assert not {"shell", "broken"} & set(snapshot.descriptions)
    with pytest.raises(ex.UnknownCommandError):
        ex.answer_describe_command(snapshot, "shell")


def test_failed_snapshot() -> None:
    snapshot = ex.failed_snapshot(4, "the build failed")
    assert (snapshot.generation, snapshot.commands, snapshot.error) == (4, (), "the build failed")
    assert dict(snapshot.descriptions) == {}


def test_snapshot_tables_help_topics_and_typing_rules() -> None:
    app = SnapshotApp(multiline_commands=["note"])
    app.onecmd_plus_hooks("alias create ll shell ls -l")
    app.onecmd_plus_hooks("macro create twice {1} {1}")
    snapshot = ex.build_snapshot(app, 1)
    assert ex.Alias("ll", "shell ls -l") in snapshot.aliases
    assert ex.Macro("twice", "{1} {1}", 1) in snapshot.macros
    assert ex.Shortcut("?", "help") in snapshot.shortcuts
    assert "extra" in snapshot.help_topics
    assert "status" not in snapshot.help_topics
    assert snapshot.typing == ex.TypingRules(allow_redirection=True, terminators=(";",), multiline_commands=("note",))


def test_snapshot_generation_and_time() -> None:
    snapshot = ex.build_snapshot(cmd2.Cmd(), 7)
    assert snapshot.generation == 7
    assert datetime.fromisoformat(snapshot.built_at).tzinfo is not None


def test_answer_list_commands() -> None:
    app = SnapshotApp()
    snapshot = ex.build_snapshot(app, 3)
    answer = ex.answer_list_commands(snapshot)
    assert (answer.generation, answer.built_at) == (3, snapshot.built_at)
    names = [category.name for category in answer.categories]
    assert names == sorted(names, key=cmd2.utils.DEFAULT_STR_SORT_KEY)
    assert {"Cmd2 Commands", "Gated", "Snapshot Commands"} <= set(names)
    server = next(command for category in answer.categories for command in category.commands if command.name == "server")
    assert set(server.subcommands) == {"list", "add", "tag"}
    assert (answer.help_topics, answer.typing) == (snapshot.help_topics, snapshot.typing)


def test_answer_describe_command() -> None:  # Review Focus 1
    app = SnapshotApp()
    app.disable_command("gated", "not now")
    snapshot = ex.build_snapshot(app, 3)
    answer = ex.answer_describe_command(snapshot, "  server   tag  add ")
    assert (answer.generation, answer.description.path) == (3, "server tag add")
    assert ex.answer_describe_command(snapshot, "server ls").description.path == "server list"
    for missing in ("nonesuch", "", "gated", "secret"):
        with pytest.raises(ex.UnknownCommandError) as raised:
            ex.answer_describe_command(snapshot, missing)
        assert "status" in str(raised.value)
        assert "server" in str(raised.value)
    with pytest.raises(ex.UnknownCommandError) as raised:
        ex.answer_describe_command(snapshot, "server nonesuch")
    assert {"list", "add", "tag"} <= set(re.findall(r"\w+", str(raised.value)))


def test_answer_tables() -> None:
    snapshot = ex.build_snapshot(SnapshotApp(), 3)
    answer = ex.answer_tables(snapshot)
    assert (answer.generation, answer.shortcuts, answer.aliases, answer.macros) == (
        3,
        snapshot.shortcuts,
        snapshot.aliases,
        snapshot.macros,
    )
