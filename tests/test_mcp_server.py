"""Tests of optional MCP command discovery and the fleet example."""

import argparse
import asyncio
import contextlib
import dataclasses
import functools
import importlib.util
import io
import itertools
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Group
from rich.text import Text

import cmd2
from cmd2 import _mcp_server as server_api
from cmd2 import _mcp_snapshot as snapshot_api
from cmd2 import rich_utils as ru
from cmd2 import string_utils as su

from .conftest import run_cmd, with_ansi_style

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


def test_unconfigured_cmd_does_not_load_mcp_or_publish_snapshots() -> None:
    code = (
        "import cmd2, io, sys\n"
        "app = cmd2.Cmd(stdin=io.StringIO('quit\\n'), allow_cli_args=False)\n"
        "app.onecmd_plus_hooks('alias create usage help')\n"
        "app.cmdloop()\n"
        "app.mcp_stop()\n"
        "assert app.mcp_url is None\n"
        "assert app.mcp_status() == ['No MCP server: no port was configured']\n"
        "assert not {'cmd2._mcp_server', 'cmd2._mcp_snapshot', 'mcp', 'uvicorn'} & sys.modules.keys()\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_start_requires_a_configured_port() -> None:
    with pytest.raises(ValueError, match="mcp_port"):
        cmd2.Cmd().mcp_start()


def test_plain_text() -> None:
    styled = "\x1b[1mbold\x1b[0m \x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\"
    assert snapshot_api.plain_text(styled) == "bold link"
    assert snapshot_api.plain_text(None) == ""
    assert snapshot_api.plain_text("\x9b31mred\x9b0m") == "red"  # 8-bit CSI
    assert snapshot_api.plain_text("\x9d8;;https://example.com\x07link\x9d8;;\x07") == "link"  # 8-bit OSC, ended by BEL
    assert snapshot_api.plain_text("\x9d8;;https://example.com\x9clink\x9d8;;\x9c") == "link"  # 8-bit OSC, ended by ST
    assert snapshot_api.plain_text("a\x85b\x80c\x9fd") == "abcd"  # lone C1 characters
    rendered = snapshot_api.plain_text(Group(Text("one", style="bold red"), "two"))
    assert "one" in rendered
    assert "two" in rendered
    assert_plain(rendered)


def _note(*flags: str, **kwargs: Any) -> str | None:
    parser = cmd2.Cmd2ArgumentParser()
    return snapshot_api.argument_note(parser.add_argument(*flags, **kwargs))


@pytest.mark.parametrize(
    ("flags", "kwargs"),
    [
        (("name",), {}),
        (("names",), {"nargs": "+", "help": "which ones"}),
        (("--dry-run",), {"action": "store_true"}),  # a default of False says nothing which usage does not
        (("--verbose", "-v"), {"action": "store_false"}),
        (("--env",), {"choices": ["dev", "prod"]}),  # help lists the choices where the argument is named
        (("--env",), {"choices": ["dev", "prod"], "metavar": "ENV", "help": "one of %(choices)s"}),
        (("--lines",), {"default": 10, "help": "how many (default: %(default)s)"}),
        (("--tags",), {"nargs": "*", "default": []}),
        (("--label",), {"default": ""}),
    ],
)
def test_an_argument_which_help_shows_in_full_has_no_note(flags, kwargs) -> None:
    assert _note(*flags, **kwargs) is None


def test_argument_note_is_named_as_help_names_the_argument() -> None:
    assert _note("-n", "--lines", default=10, metavar="COUNT") == "-n, --lines: parser default 10"
    assert _note("level", nargs="?", default="info") == 'level: parser default "info"'
    assert _note("level", nargs="?", default="info", metavar="LEVEL") == 'LEVEL: parser default "info"'
    assert _note("pair", nargs=2, metavar=("A", "B"), default=[1, 2]) == "A B: parser default [1, 2]"


def test_argument_note_gives_choices_which_a_metavar_hides() -> None:
    assert _note("--env", choices=["dev", "staging", "prod"], metavar="ENV") == "--env: one of dev, staging, prod"
    assert _note("--count", type=int, choices=[1, 2], metavar="N") == "--count: one of 1, 2; type int"


def test_argument_note_default_which_json_cannot_hold() -> None:
    assert _note("--out", default=Path("out")) == f"--out: parser default {Path('out')!r}"


def test_argument_note_default_with_non_scalar_equality_uses_repr() -> None:
    class ArrayDefault:
        __hash__ = None

        def __eq__(self, other: object) -> bool:
            raise ValueError("equality has no scalar truth value")

    default = ArrayDefault()
    assert _note("--values", default=default) == f"--values: parser default {default!r}"


def test_argument_note_default_which_is_data_is_written_as_json_without_escape_sequences() -> None:
    assert _note("--meta", default={"tags": ["a", "\x1b[31mred\x1b[0m"], "depth": 2}) == (
        '--meta: parser default {"tags": ["a", "red"], "depth": 2}'
    )
    assert _note("--label", default='say "hi"\n') == r'--label: parser default "say \"hi\"\n"'  # one line, whatever it holds


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), {"limits": [float("inf")]}])
def test_argument_note_nonfinite_default_uses_plain_repr(value: Any) -> None:
    assert _note("--limit", default=value) == f"--limit: parser default {value!r}"


def test_argument_note_says_that_the_application_supplies_the_values_and_never_asks_it() -> None:
    def provider(_: cmd2.Cmd) -> list[str]:
        raise AssertionError("the provider was called")

    assert _note("server", choices_provider=provider) == "server: its values come from the application and are not listed here"
    completed = _note("path", completer=cmd2.Cmd.path_complete)
    assert completed == "path: the prompt completes its values with Tab, and they are not listed here"


@pytest.mark.parametrize(
    "kwargs",
    [{"action": "append"}, {"action": "append_const", "const": 1}, {"action": "count"}, {"action": "extend", "nargs": "+"}],
)
def test_argument_note_repeatable(kwargs) -> None:
    assert _note("--tag", **kwargs) == "--tag: may be given more than once"


def test_argument_note_of_an_awkward_shape() -> None:  # Review Focus 5
    partial = _note("--mask", type=functools.partial(int, base=16))
    assert partial is not None
    assert partial.startswith("--mask: type functools.partial(")
    styled = _note(
        "--color",
        dest="\x1b[1mcolor\x1b[0m",
        choices=["\x1b[31mred\x1b[0m"],
        default="\x1b[31mred\x1b[0m",
        metavar="\x1b[1mCOLOR\x1b[0m",
        help="\x1b[1mpick\x1b[0m",
    )
    assert styled == '--color: one of red; parser default "red"'  # Review Focus 3
    positional = _note("\x1b[1mcolor\x1b[0m", default="x", nargs="?")
    assert positional == 'color: parser default "x"'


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

    @cmd2.as_subcommand_to("server", "tag", server_tag_parser, help="Change a server's tags.", aliases=["t"])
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
    quiet_parser.add_argument("--internal", default="on", help=argparse.SUPPRESS)

    @cmd2.with_argparser(quiet_parser)
    def do_quiet(self, _: argparse.Namespace) -> None:
        pass

    rich_parser = cmd2.Cmd2ArgumentParser(description=Group(Text("Rich description.", style="bold"), "Second line."))

    @cmd2.with_argparser(rich_parser)
    def do_rich(self, _: argparse.Namespace) -> None:
        pass

    account_parser = cmd2.Cmd2ArgumentParser()
    account_parser.add_subparsers(title="subcommands")

    @cmd2.with_argparser(account_parser)
    def do_account(self, ns: argparse.Namespace) -> None:
        ns.cmd2_subcommand_func(ns)

    @cmd2.as_subcommand_to("account", "list", cmd2.Cmd2ArgumentParser(), help="List the accounts.")
    def account_list(self, _: argparse.Namespace) -> None:
        pass

    @cmd2.as_subcommand_to("account", "purge", cmd2.Cmd2ArgumentParser(), help=argparse.SUPPRESS, aliases=["wipe"])
    def account_purge(self, _: argparse.Namespace) -> None:
        pass

    @cmd2.as_subcommand_to("account", "show", cmd2.Cmd2ArgumentParser(description="Show one account."))  # no help=
    def account_show(self, _: argparse.Namespace) -> None:
        pass


def _descriptions(app: cmd2.Cmd, command: str) -> dict[str, Any]:
    func = app.get_command_func(command)
    assert func is not None
    parser = app.command_parsers.get(func)
    assert parser is not None
    return snapshot_api.describe_parser(parser, command, "a summary")


def test_parser_subcommands_three_deep_by_path() -> None:
    found = _descriptions(ParserApp(), "server")
    assert set(found) == {
        "server",
        "server list",
        "server add",
        "server tag",
        "server tag add",
        "server tag remove",
    }
    assert found["server list"].path == "server list"  # each subcommand once, by its name: not by "ls" or "t"
    assert found["server tag add"].notes == ()  # help says all there is about name and tag, and -h is never noted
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


def test_parser_leaves_out_a_suppressed_subcommand_with_its_alias() -> None:
    found = _descriptions(ParserApp(), "account")
    by_name = {subcommand.name: subcommand for subcommand in found["account"].subcommands}
    assert set(by_name) == {"list", "show"}  # not "purge", which help=argparse.SUPPRESS hides from help
    assert by_name["list"].summary == "List the accounts."
    assert by_name["show"].summary == "Show one account."  # added with no help=: its parser's description
    assert set(found) == {"account", "account list", "account show"}  # neither "account purge" nor "account wipe"
    summaries = [description.summary for description in found.values()]
    summaries += [subcommand.summary for description in found.values() for subcommand in description.subcommands]
    assert argparse.SUPPRESS not in summaries


def test_parser_usage_and_help_leave_out_a_suppressed_subcommand_without_changing_the_parser() -> None:
    app = ParserApp()
    account = _descriptions(app, "account")["account"]
    for text in (account.usage, account.help):
        assert "purge" not in text
        assert "wipe" not in text
        assert argparse.SUPPRESS not in text  # argparse itself shows "purge (wipe)  ==SUPPRESS==" in help
    assert "{list,show}" in account.usage
    assert "List the accounts." in account.help  # the subcommands which help lists are still there
    func = app.get_command_func("account")
    assert func is not None
    parser = app.command_parsers.get(func)
    assert parser is not None
    assert "{list,purge,wipe,show}" in parser.format_usage()  # the parser which "help account" uses is as it was
    assert "purge" in parser.get_subparsers_action().choices


def test_many_subcommand_names_do_not_restore_hidden_help(monkeypatch) -> None:
    monkeypatch.setattr(snapshot_api, "MAX_CHOICES", 2)
    parser = cmd2.Cmd2ArgumentParser()
    parser.add_argument("folder", choices=["a", "b", "c"])
    parser.add_argument("--color", choices=["red", "blue", "green"], help="one of %(choices)s")
    subs = parser.add_subparsers()
    subs.add_parser("list", aliases=["ls"], help="List entries.")
    subs.add_parser("hidden", help=argparse.SUPPRESS)
    root = snapshot_api.describe_parser(parser, "entries", "")["entries"]
    assert "[--color COLOR] folder" in root.usage
    assert "one of (choices omitted)" in root.help
    assert "{list,ls}" in root.usage
    assert "List entries." in root.help
    assert "hidden" not in root.help


@pytest.mark.parametrize("aliases", [[], ["end"]])
def test_literal_end_of_options_as_a_subcommand_name(aliases) -> None:
    parser = cmd2.Cmd2ArgumentParser(prefix_chars="+")
    parser.add_subparsers(required=True).add_parser("--", aliases=aliases)
    found = snapshot_api.describe_parser(parser, "p", "")
    if snapshot_api._subparser_consumes_separator():
        assert parser.parse_args(["--", "--"]) == argparse.Namespace()
        assert found["p --"].usage == "Usage: p -- -- [-h]"
        assert found["p"].subcommands[0].aliases == tuple(aliases)
    else:
        assert [child.name for child in found["p"].subcommands] == aliases
        assert "p --" not in found
    if aliases:
        assert parser.parse_args(["end"]) == argparse.Namespace()


def test_child_help_reuses_the_bounded_parent_positionals() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="pick")
    parser.add_argument("id", type=int, choices=range(1010))
    child = parser.add_subparsers().add_parser("show")
    child.add_subparsers().add_parser("all")
    parser.update_prog("pick")
    original = child.prog
    found = snapshot_api.describe_parser(parser, "pick", "")
    for path in ("pick show", "pick show all"):
        expected = path.replace("pick", "pick id")
        assert found[path].usage.startswith(f"Usage: {expected} ")
        assert found[path].help.startswith(found[path].usage)
        assert "{0,1," not in found[path].help
    assert child.prog == original


@pytest.mark.parametrize("prefix", ["custom invocation", "pick custom"])
def test_child_help_preserves_an_explicit_subparser_prefix(prefix: str) -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="pick")
    parser.add_subparsers(prog=prefix).add_parser("show")
    child = snapshot_api.describe_parser(parser, "pick", "")["pick show"]
    assert child.usage == f"Usage: {prefix} show [-h]"


def test_child_help_preserves_a_custom_prefix_built_by_update_prog() -> None:
    class CustomParser(cmd2.Cmd2ArgumentParser):
        def _build_subparsers_prog_prefix(self, positionals: list[argparse.Action]) -> str:
            return "custom invocation"

    parser = CustomParser()
    parser.add_subparsers().add_parser("show")
    parser.update_prog("pick")
    child = snapshot_api.describe_parser(parser, "pick", "")["pick show"]
    assert child.usage == "Usage: custom invocation show [-h]"


def test_child_help_reflects_changed_parent_choices() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="pick")
    choice = parser.add_argument("value", choices=("foo", "bar"))
    parser.add_subparsers().add_parser("go")
    choice.choices = ("baz",)
    assert parser.parse_args(["baz", "go"]).value == "baz"
    child = snapshot_api.describe_parser(parser, "pick", "")["pick go"]
    assert child.usage == "Usage: pick {baz} go [-h]"
    assert child.help.startswith(child.usage)


def test_child_usage_orders_trailing_parent_positionals_at_each_depth() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="run")
    child = parser.add_subparsers().add_parser("show")
    leaf = child.add_subparsers().add_parser("line")
    leaf.add_argument("number")
    child.add_argument("section")
    parser.add_argument("file")
    assert vars(parser.parse_args(["show", "line", "5", "header", "notes"])) == {
        "number": "5",
        "section": "header",
        "file": "notes",
    }
    found = snapshot_api.describe_parser(parser, "run", "")
    assert found["run show"].usage == "Usage: run show [-h] {line} ... section file"
    description = found["run show line"]
    assert description.usage == "Usage: run show line [-h] number section file"
    assert description.help.startswith(description.usage)
    assert leaf.format_usage().strip() == "Usage: run show line [-h] number"


def test_child_custom_usage_includes_trailing_parent_positional() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="run")
    child = parser.add_subparsers().add_parser("show", usage="%(prog)s ROW")
    child.add_argument("row")
    parser.add_argument("file", metavar="FILE")
    description = snapshot_api.describe_parser(parser, "run", "")["run show"]
    assert description.usage == "Usage: run show ROW FILE"
    assert description.help.startswith(description.usage)


def test_reserved_positionals_keep_only_the_first_metavar_for_one_or_more_values() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="run")
    child = parser.add_subparsers().add_parser("show")
    child.add_argument("row")
    parser.add_argument("--verbose", action="store_true")
    files = parser.add_argument("files", nargs="+", metavar=("FIRST", "MORE"))

    assert vars(parser.parse_args(["--verbose", "show", "1", "notes"])) == {"row": "1", "files": ["notes"], "verbose": True}
    [reserved] = snapshot_api._reserved_positionals(parser)
    assert (reserved.dest, reserved.nargs, reserved.metavar) == ("files", 1, ("FIRST",))
    assert (files.nargs, files.metavar) == ("+", ("FIRST", "MORE"))


@pytest.mark.parametrize(
    ("nargs", "reserved", "suffix"), [("?", 0, ""), ("*", 0, ""), ("+", 1, " file"), ((2, 4), 2, " file{2}")]
)
def test_child_usage_shows_only_reserved_parent_words(nargs, reserved, suffix) -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="run", exit_on_error=False)
    child = parser.add_subparsers().add_parser("show")
    child.add_argument("row")
    parser.add_argument("file", nargs=nargs)
    words = ["show", "1", *(["notes"] * reserved)]
    assert parser.parse_args(words).row == "1"
    with pytest.raises((argparse.ArgumentError, SystemExit)):
        parser.parse_args([*words, "extra"])
    description = snapshot_api.describe_parser(parser, "run", "")["run show"]
    assert description.usage == f"Usage: run show [-h] row{suffix}"
    assert description.help.startswith(description.usage)


@pytest.mark.parametrize("positional", [False, True])
def test_child_help_includes_required_parent_options(positional: bool) -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="pick")
    parser.add_argument("--id", type=int, choices=range(1010), required=True)
    if positional:
        parser.add_argument("group")
    parser.add_subparsers().add_parser("show")
    parser.update_prog("pick")
    description = snapshot_api.describe_parser(parser, "pick", "")["pick show"]
    expected = "pick --id ID group show" if positional else "pick --id ID show"
    assert description.usage == f"Usage: {expected} [-h]"
    assert description.help.startswith(description.usage)


def test_nested_child_usage_preserves_tabs_and_required_parent_group() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="pick")
    parent = parser.add_subparsers().add_parser("has\ttab")
    group = parent.add_mutually_exclusive_group(required=True)
    group.add_argument("--id")
    group.add_argument("--name")
    parent.add_subparsers().add_parser("show")
    parser.update_prog("pick")
    child = snapshot_api.describe_parser(parser, "pick", "")['pick "has\ttab" show']
    assert child.usage == 'Usage: pick "has\ttab" (--id ID | --name NAME) show [-h]'


@pytest.mark.parametrize("name", ["-x", "--"])
def test_option_like_subcommand_after_a_positional_is_reachable(name) -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="owner")
    parser.add_argument("user")
    parser.add_subparsers(dest="action", required=True).add_parser(name)
    assert parser.parse_args(["--", "alice", name]).action == name
    child = snapshot_api.describe_parser(parser, "owner", "")[f"owner {name}"]
    assert child.usage == f"Usage: owner user -- {name} [-h]"


def test_option_like_subcommand_without_a_positional_matches_running_argparse() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="run", exit_on_error=False)
    parser.add_subparsers(dest="sub", required=True).add_parser("-x")
    found = snapshot_api.describe_parser(parser, "run", "")
    try:
        parsed = parser.parse_args(["--", "-x"])
    except argparse.ArgumentError:
        assert found["run"].subcommands == ()
        assert "run -x" not in found
    else:
        assert parsed.sub == "-x"
        assert [s.typed for s in found["run"].subcommands] == ["-x"]
        assert found["run -x"].usage == "Usage: run -- -x [-h]"


def test_help_width_is_local_to_the_formatter(monkeypatch) -> None:
    seen = []

    class ObserveWidth:
        def __cmd2_argparse_help__(self, formatter):
            seen.append((os.environ["COLUMNS"], formatter.console.width))
            return "Width test."

    monkeypatch.setenv("COLUMNS", "21")
    parser = cmd2.Cmd2ArgumentParser(description=ObserveWidth())
    assert "Width test." in snapshot_api.describe_parser(parser, "width", "")["width"].help
    assert seen == [("21", snapshot_api.HELP_WIDTH)]


def test_parser_usage_shows_exclusive_groups() -> None:
    # Nothing but usage says which arguments exclude each other, or that one of a group is required.
    logs = _descriptions(ParserApp(), "logs")["logs"]
    assert logs.usage == "Usage: logs [-h] [--follow | --since SINCE] service"
    pick = _descriptions(ParserApp(), "pick")["pick"]
    assert pick.usage == "Usage: pick [-h] (--first | --last)"


def test_parser_usage_requires_the_one_visible_member_of_a_required_exclusive_group() -> None:
    parser = cmd2.Cmd2ArgumentParser()
    required = parser.add_mutually_exclusive_group(required=True)
    required.add_argument("--current", action="store_true")
    required.add_argument("--legacy", action="store_true", help=argparse.SUPPRESS)
    optional = parser.add_mutually_exclusive_group()
    optional.add_argument("--fast", action="store_true")
    optional.add_argument("--old", action="store_true", help=argparse.SUPPRESS)
    upgrade = snapshot_api.describe_parser(parser, "upgrade", "a summary")["upgrade"]
    # argparse refuses the command with neither --current nor --legacy, and --legacy is hidden: so --current must be given.
    assert upgrade.usage == "Usage: upgrade [-h] --current [--fast]"


def test_parser_leaves_out_a_suppressed_argument() -> None:
    quiet = _descriptions(ParserApp(), "quiet")["quiet"]
    assert "--internal" not in quiet.help
    assert quiet.notes == ()  # though its default would be noted if it were shown


def test_parser_usage_and_help_are_plain_text() -> None:
    add = _descriptions(ParserApp(), "server")["server tag add"]
    assert "server tag add" in add.usage
    assert "tag" in add.help.lower()
    assert (add.has_parser, add.error) == (True, None)


def test_parser_usage_and_help_have_no_trailing_newline() -> None:
    # argparse ends usage with a newline and help with two, so a client which printed them would print empty lines after.
    found = _descriptions(ParserApp(), "server")
    for description in found.values():
        assert description.usage
        assert description.help
        assert description.usage == description.usage.rstrip()
        assert description.help == description.help.rstrip()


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
    snapshot = snapshot_api.build_snapshot(app, 1)
    assert snapshot.error is None
    assert _names(snapshot) == set(app.get_visible_commands())
    assert [command.name for command in snapshot.commands if command.error] == []
    assert {command.category for command in snapshot.commands} == {"Cmd2 Commands"}
    assert snapshot.descriptions["shell"].usage == "Usage: shell [-h] command ..."  # the rest of the line
    assert snapshot.descriptions["alias"].subcommand_required is True
    assert "[-r | -e | -o FILE | -c]" in snapshot.descriptions["history"].usage
    assert snapshot.descriptions["history"].notes == (
        "-o, --output-file: the prompt completes its values with Tab, and they are not listed here",
    )
    assert "alias create" in snapshot.descriptions


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_snapshot_holds_no_escape_character() -> None:
    app = SnapshotApp()
    app.onecmd_plus_hooks("alias create red echo \x1b[31mred\x1b[0m")  # Review Focus 3
    assert_plain(snapshot_api.build_snapshot(app, 1))
    assert_plain(snapshot_api.build_snapshot(cmd2.Cmd(), 1))


def test_snapshot_commands_with_no_parser() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 1)
    status = snapshot.descriptions["status"]
    assert (status.has_parser, status.notes, status.summary) == (False, (), "Show the status.")
    assert status.help == "Show the status.\n\nNothing is contacted."
    assert snapshot.descriptions["note"].has_parser is False
    bare = snapshot.descriptions["bare"]  # Review Focus 5
    assert (bare.summary, bare.help, bare.error) == ("", "", None)


def test_snapshot_annotated_command() -> None:
    scale = snapshot_api.build_snapshot(SnapshotApp(), 1).descriptions["scale"]
    assert scale.usage == "Usage: scale [-h] service replicas"
    assert scale.notes == ("replicas: type int",)


def test_snapshot_leaves_out_hidden_and_disabled_commands() -> None:
    app = SnapshotApp()
    app.disable_command("gated", "not now")
    snapshot = snapshot_api.build_snapshot(app, 1)
    assert not {"secret", "gated"} & _names(snapshot)
    assert "gated" not in snapshot.descriptions
    app.enable_command("gated")
    assert "gated" in _names(snapshot_api.build_snapshot(app, 2))


def test_snapshot_lists_a_command_which_cannot_be_described() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 1)
    broken = next(command for command in snapshot.commands if command.name == "broken")
    assert "boom" in broken.error
    assert broken.category == "Snapshot Commands"
    assert "boom" in snapshot.descriptions["broken"].error
    assert snapshot.error is None
    assert snapshot.descriptions["status"].error is None


def test_multiline_rules_only_name_published_commands() -> None:
    app = SnapshotApp(multiline_commands=["note", "secret", "gated", "bare"])
    app.disable_command("gated", "disabled")
    snapshot = snapshot_api.build_snapshot(app, 1, leave_out=["bare"])
    assert snapshot.typing.multiline_commands == ("note",)
    assert "over several lines, until a terminator: note\n" in snapshot_api.answer_help(snapshot)


def test_quote_mode_is_looked_up_once_per_parsed_command() -> None:
    class SpecApp(SpacedApp):
        def get_argparse_command_spec(self, func):
            if func == self.do_parserless:
                raise ValueError("parserless command has no spec")
            if func == self.do_report:
                raise ValueError("broken spec")
            if func == self.do_kept:
                self.kept_lookups += 1
            return super().get_argparse_command_spec(func)

        def do_parserless(self, _: cmd2.Statement) -> None:
            """A free-form command."""

    app = SpecApp()
    app.kept_lookups = 0
    snapshot = snapshot_api.build_snapshot(app, 1)
    assert snapshot.descriptions["parserless"].error is None
    assert "broken spec" in snapshot.descriptions["report"].error
    assert app.kept_lookups == 1
    assert snapshot_api.find_description(snapshot, 'kept "list all"').path == 'kept "list all"'


def test_command_lookup_errors_are_reported_without_losing_other_descriptions() -> None:
    class IncompleteApp(SnapshotApp):
        def get_visible_commands(self) -> list[str]:
            return [*super().get_visible_commands(), "missing"]

        def get_command_category(self, func):
            if func == self.do_status:
                raise LookupError("missing category")
            return super().get_command_category(func)

    snapshot = snapshot_api.build_snapshot(IncompleteApp(), 1)
    listed = {command.name: command for command in snapshot.commands}
    for name, message in (("missing", "no function for the command"), ("status", "missing category")):
        assert listed[name].category == ""
        assert message in listed[name].error
        assert snapshot.descriptions[name].error == listed[name].error
    assert snapshot.descriptions["note"].error is None


def test_snapshot_summary_from_a_rich_description_when_there_is_no_docstring() -> None:
    assert snapshot_api.build_snapshot(SnapshotApp(), 1).descriptions["rich"].summary == "Rich description."


def test_formatter_aware_descriptions_supply_command_and_subcommand_summaries() -> None:
    class NotesApp(cmd2.Cmd):
        notes = cmd2.Cmd2ArgumentParser(description=cmd2.TextGroup("Notes", "Manage notes."))
        notes.add_subparsers().add_parser("add", description=cmd2.TextGroup("Add", "Create a note."))

        @cmd2.with_argparser(notes)
        def do_notes(self, _: argparse.Namespace) -> None:
            pass

    snapshot = snapshot_api.build_snapshot(NotesApp(), 1)
    command = next(command for command in snapshot.commands if command.name == "notes")
    assert command.summary == "Notes:"
    root = snapshot.descriptions["notes"]
    assert root.subcommands[0].summary == snapshot.descriptions["notes add"].summary == "Add:"


def test_snapshot_leaves_out_the_commands_it_is_told_to() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 1, leave_out={"shell", "broken"})
    assert not {"shell", "broken"} & _names(snapshot)
    assert not {"shell", "broken"} & set(snapshot.descriptions)
    with pytest.raises(snapshot_api.UnknownCommandError):
        snapshot_api.find_description(snapshot, "shell")


def test_failed_snapshot() -> None:
    snapshot = snapshot_api.failed_snapshot(4, "the build failed")
    assert (snapshot.generation, snapshot.commands, snapshot.error) == (4, (), "the build failed")
    assert dict(snapshot.descriptions) == {}


def test_snapshot_tables_help_topics_and_typing_rules() -> None:
    app = SnapshotApp(multiline_commands=["note"])
    app.onecmd_plus_hooks("alias create ll shell ls -l")
    app.onecmd_plus_hooks("macro create twice {1} {1}")
    snapshot = snapshot_api.build_snapshot(app, 1)
    assert snapshot_api.Alias("ll", "shell ls -l") in snapshot.aliases
    assert snapshot_api.Macro("twice", "{1} {1}", 1) in snapshot.macros
    assert snapshot_api.Shortcut("?", "help") in snapshot.shortcuts
    assert "extra" in snapshot.help_topics
    assert "status" not in snapshot.help_topics
    assert snapshot.typing == snapshot_api.TypingRules(
        allow_redirection=True, terminators=(";",), multiline_commands=("note",)
    )


def test_snapshot_generation_and_time() -> None:
    snapshot = snapshot_api.build_snapshot(cmd2.Cmd(), 7)
    assert snapshot.generation == 7
    assert datetime.fromisoformat(snapshot.built_at).tzinfo is not None


def _overview(app: cmd2.Cmd) -> str:
    return snapshot_api.answer_help(snapshot_api.build_snapshot(app, 1))


def test_help_with_no_command_lists_the_commands_by_category() -> None:
    app = SnapshotApp()
    text = _overview(app)
    assert_plain(text)
    lines = text.splitlines()
    assert lines[0].startswith("Commands, by help category.")
    names = [line for line in lines if line in {"Cmd2 Commands", "Gated", "Snapshot Commands"}]
    assert names == sorted(names, key=cmd2.utils.DEFAULT_STR_SORT_KEY)
    assert len(names) == 3
    listed = {line.split()[0]: line for line in lines if line.startswith("  ")}
    assert set(app.get_visible_commands()) <= set(listed)
    assert "secret" not in listed  # a hidden command
    assert listed["status"].split(None, 1)[1] == "Show the status. (free-form arguments)"
    subcommands = re.search(r" \(subcommands: (.+)\)$", listed["server"])
    assert subcommands is not None
    assert set(subcommands[1].split(", ")) == {"list", "add", "tag"}
    assert listed["bare"].split() == ["bare", "(free-form", "arguments)"]  # no summary
    assert listed["broken"].split(None, 1)[1] == "This command could not be described: RuntimeError: boom"
    # The summaries start in one column.
    assert len({line.index(line.split()[1]) for name, line in listed.items() if name in ("status", "server", "alias")}) == 1


def test_help_with_no_command_lists_what_else_can_be_typed_and_how() -> None:
    app = SnapshotApp(multiline_commands=["note"])
    app.onecmd_plus_hooks("alias create ll shell ls -l")
    app.onecmd_plus_hooks("macro create twice {1} {1}")
    app.onecmd_plus_hooks("macro create now shell date")
    text = _overview(app)
    assert "\nHelp topics which are not commands: extra\n" in text
    assert "\nShortcuts:\n  ! = shell\n" in text
    assert "\n  ? = help\n" in text
    assert "\nAliases:\n  ll = shell ls -l\n" in text
    assert "\nMacros:\n  now = shell date\n  twice = {1} {1} (at least 1 argument)\n" in text
    rules = text[text.index("Typing a command line:") :].splitlines()
    assert rules[1:] == [
        "  A command ends at the end of its line, or at a terminator: ;",
        "  These commands go on over several lines, until a terminator: note",
        '  Output can be redirected: "> file", ">> file" and "| shell command".',
    ]


def test_help_with_no_command_leaves_out_the_sections_which_are_empty() -> None:
    app = cmd2.Cmd(allow_redirection=False, shortcuts={})
    text = _overview(app)
    for heading in ("Help topics", "Shortcuts:", "Aliases:", "Macros:", "go on over several lines"):
        assert heading not in text
    assert text.endswith("\n  Output redirection is turned off.")


def test_help_with_no_command_is_the_same_for_a_blank_one() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 1)
    assert (
        snapshot_api.answer_help(snapshot, "  \t ")
        == snapshot_api.answer_help(snapshot)
        == snapshot_api.answer_help(snapshot, "")
    )


class NotedApp(cmd2.Cmd):
    """An application with a command whose help leaves something out about two of its three arguments."""

    def services(self) -> list[str]:
        raise AssertionError("the provider was called")

    deploy_parser = cmd2.Cmd2ArgumentParser(description="Deploy a service.")
    deploy_parser.add_argument("service", choices_provider=services, help="the service")
    deploy_parser.add_argument("--env", choices=["dev", "prod"], metavar="ENV", default="dev", help="where to")
    deploy_parser.add_argument("--dry-run", action="store_true", help="change nothing")

    @cmd2.with_argparser(deploy_parser)
    def do_deploy(self, _: argparse.Namespace) -> None:
        pass


def test_help_for_a_command_is_its_help_then_what_help_leaves_out() -> None:
    snapshot = snapshot_api.build_snapshot(NotedApp(), 1)
    deploy = snapshot.descriptions["deploy"]
    assert deploy.notes == (
        "service: its values come from the application and are not listed here",
        '--env: one of dev, prod; parser default "dev"',
    )
    text = snapshot_api.answer_help(snapshot, "deploy")
    assert_plain(text)
    assert deploy.help.startswith("Usage: deploy [-h] [--env ENV] [--dry-run] service\n\nDeploy a service.")
    assert text == (
        f"{deploy.help}\n\n"
        "What the help above does not show:\n"
        "  service: its values come from the application and are not listed here\n"
        '  --env: one of dev, prod; parser default "dev"'
    )
    # A command whose help says it all is its help and nothing more.
    assert snapshot_api.answer_help(snapshot, "quit") == snapshot.descriptions["quit"].help


def test_help_for_a_command_names_its_subcommands_as_they_are_typed() -> None:
    snapshot = snapshot_api.build_snapshot(ParserApp(), 1)
    how = "For the help of one, ask for its path, such as"
    text = snapshot_api.answer_help(snapshot, "server")
    assert text.startswith(snapshot.descriptions["server"].help)
    last = text.splitlines()[-1]
    found = re.fullmatch(rf'Subcommands, as typed: ([\w, ]+)\. One of them is required\. {how} "server (\w+)"\.', last)
    assert found is not None
    assert set(found[1].split(", ")) == {"list", "add", "tag"}
    assert found[2] == found[1].split(", ")[0]
    # Help does not say whether a subcommand is required, so the answer does, and only where one is.
    tag = snapshot_api.answer_help(snapshot, "server tag").splitlines()[-1]
    assert tag == f'Subcommands, as typed: add, remove. {how} "server tag add".'
    assert "Subcommands, as typed" not in snapshot_api.answer_help(snapshot, "server tag add")


def test_help_for_a_command_with_no_parser_is_its_docstring() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 1)
    free_form = "It has no argument parser: everything typed after its name is given to it as text."
    assert snapshot_api.answer_help(snapshot, "status") == f"Show the status.\n\nNothing is contacted.\n\n{free_form}"
    assert snapshot_api.answer_help(snapshot, "bare") == f'"bare" has no help text.\n\n{free_form}'
    assert snapshot_api.answer_help(snapshot, "broken") == "This command could not be described: RuntimeError: boom"


def test_help_says_first_that_the_description_is_out_of_date() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 1)
    stale = dataclasses.replace(snapshot, stale_reason="RuntimeError: a defect")
    note = "The description is out of date: RuntimeError: a defect\n\n"
    for command in ("", "status"):
        assert snapshot_api.answer_help(stale, command) == note + snapshot_api.answer_help(snapshot, command)


def test_snapshot_preserves_the_configured_help_sort_order(monkeypatch: pytest.MonkeyPatch) -> None:
    class Tasks(cmd2.Cmd):
        @cmd2.with_category("Group10")
        def do_task2(self, _: cmd2.Statement) -> None:
            pass

        @cmd2.with_category("Group2")
        def do_task10(self, _: cmd2.Statement) -> None:
            pass

        def help_topic2(self) -> None:
            pass

        def help_topic10(self) -> None:
            pass

    with monkeypatch.context() as patch:
        patch.setattr(cmd2.utils, "DEFAULT_STR_SORT_KEY", cmd2.utils.NATURAL_SORT_KEY)
        snapshot = snapshot_api.build_snapshot(Tasks(), 1)
    assert [c.name for c in snapshot.commands if c.name.startswith("task")] == ["task2", "task10"]
    assert snapshot.help_topics == ("topic2", "topic10")
    assert [c.name for c in snapshot.categories if c.name.startswith("Group")] == ["Group2", "Group10"]
    lines = snapshot_api.answer_help(snapshot).splitlines()
    assert [line for line in lines if line.startswith("Group")] == ["Group2", "Group10"]


def test_find_description() -> None:  # Review Focus 1
    app = SnapshotApp()
    app.disable_command("gated", "not now")
    snapshot = snapshot_api.build_snapshot(app, 3)
    found = snapshot_api.find_description(snapshot, "  server   tag  add ")
    assert found is snapshot.descriptions["server tag add"]
    assert snapshot_api.answer_help(snapshot, "server t add") == snapshot_api.answer_help(snapshot, "server tag add")
    assert snapshot_api.find_description(snapshot, "server ls").path == "server list"
    assert snapshot_api.find_description(snapshot, "server t").path == "server tag"
    assert snapshot_api.find_description(snapshot, "server t add").path == "server tag add"  # an alias at any depth
    with pytest.raises(snapshot_api.UnknownCommandError, match='"server tag" has: add, remove'):
        snapshot_api.find_description(snapshot, "server t nonesuch")
    for missing in ("nonesuch", "", "gated", "secret"):
        with pytest.raises(snapshot_api.UnknownCommandError) as raised:
            snapshot_api.find_description(snapshot, missing)
        assert "status" in str(raised.value)
        assert "server" in str(raised.value)
    with pytest.raises(snapshot_api.UnknownCommandError) as raised:
        snapshot_api.find_description(snapshot, "server nonesuch")
    assert {"list", "add", "tag"} <= set(re.findall(r"\w+", str(raised.value)))


def test_describing_a_long_unknown_line_looks_up_no_further_than_the_path_which_exists() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 3)
    looked_up: list[str] = []

    class Noting(dict):
        def get(self, key: str, default: Any = None) -> Any:
            looked_up.append(key)
            return super().get(key, default)

        def __getitem__(self, key: str) -> Any:
            looked_up.append(key)
            return super().__getitem__(key)

    snapshot = dataclasses.replace(snapshot, descriptions=Noting(snapshot.descriptions))
    pasted = " word" * 5000  # a whole script, say, given in place of a command
    for line, known in (("server tag nonesuch" + pasted, 2), ("nonesuch" + pasted, 0)):
        looked_up.clear()
        with pytest.raises(snapshot_api.UnknownCommandError):
            snapshot_api.find_description(snapshot, line)
        assert len(looked_up) <= known + 1  # one for each word of the path which exists, and one more at most
        assert all(len(key.split()) <= known + 1 for key in looked_up)


def _recorded(subcommands: Any, name: str, summary: str, **kwargs: Any) -> cmd2.Cmd2ArgumentParser:
    """Add a subcommand which, when it runs, records its summary in the namespace as "ran"."""
    parser = subcommands.add_parser(name, help=summary, **kwargs)
    parser.set_defaults(ran=summary)
    return parser


class SpacedApp(cmd2.Cmd):
    """An application with subcommands whose names have in them what the prompt splits a line at, or reads as syntax.

    Running report records the summary of the subcommand which ran in ran.
    """

    report_parser = cmd2.Cmd2ArgumentParser()
    # The metavar keeps the usage on one line. On Python 3.11 and 3.12, argparse fails an assertion wrapping a usage
    # line whose choices have a tab or a run of spaces in them.
    report_subcommands = report_parser.add_subparsers(title="subcommands", metavar="SUBCOMMAND")
    _recorded(report_subcommands, "list all", "List every report.", aliases=["every one"])
    _recorded(report_subcommands, "per|site", "Report per site.")
    _recorded(report_subcommands, "a;b", "Report on a, then on b.")
    _recorded(report_subcommands, "this&that", "Report on this and that.")
    _recorded(report_subcommands, "tab\there", "Report with a tab.")
    _recorded(report_subcommands, "tab      here", "Report with six spaces.")
    _recorded(report_subcommands, "today's", "Report on today.")
    _recorded(report_subcommands, "a'b\"c", "Report on a, b and c.")
    _recorded(report_subcommands, "", "Report with no name.")
    _recorded(report_subcommands, "a' \"b", "Report which the prompt cannot take.")
    report_daily = _recorded(report_subcommands, "d' \"y", "Report daily.", aliases=["daily"])
    _recorded(report_daily.add_subparsers(title="subcommands"), "summary", "Summarize the day.")
    _recorded(report_subcommands, "weekly", "Report weekly.", aliases=["w' \"k"])
    _recorded(report_subcommands, "show", "Show one report.")
    report_list = _recorded(report_subcommands, "list", "List some reports.")
    _recorded(report_list.add_subparsers(title="subcommands"), "all", "List all of some reports.")

    owner_parser = cmd2.Cmd2ArgumentParser()
    owner_parser.add_argument("name")
    owner_subcommands = owner_parser.add_subparsers(title="subcommands")
    owner_list = owner_subcommands.add_parser("list all", help="List all of an owner's reports.")
    owner_list.add_subparsers(title="subcommands").add_parser("x y", help="Go deeper.")

    # argparse is given each word of kept with its quotation marks.
    kept_parser = cmd2.Cmd2ArgumentParser()
    kept_subcommands = kept_parser.add_subparsers(title="subcommands")
    _recorded(kept_subcommands, '"list all"', "List all, by a name with quotation marks in it.")
    _recorded(kept_subcommands, "list all", "List all, by a name without them.")
    _recorded(kept_subcommands, "show", "Show one.")

    # Names which the prompt passes to argparse whole, but which argparse takes as an option, and names which would be
    # served as another's: ab is added before a\rb, which would be served as ab, under the same path.
    odd_parser = cmd2.Cmd2ArgumentParser()
    odd_parser.add_argument("--verbose", action="store_true")
    odd_parser.add_argument("--version", action="store_true")
    odd_subcommands = odd_parser.add_subparsers(title="subcommands", metavar="SUBCOMMAND")
    _recorded(odd_subcommands, "-h", "Expand, by the name of the help option, or by its alias.", aliases=["expand"])
    _recorded(odd_subcommands, "-x", "Report by a name which argparse reads as an unknown option.")
    _recorded(odd_subcommands, "--ver", "Report by a name which abbreviates two options.")
    _recorded(odd_subcommands, "--", "Report by the name which ends the options.")
    _recorded(odd_subcommands, "-1", "Report by a name which argparse reads as a negative number.")
    _recorded(odd_subcommands, "-", "Report by a lone dash.")
    _recorded(odd_subcommands, "- x", "Report by a name with a space after its dash.")
    _recorded(odd_subcommands, "ab", "Report on ab.")
    _recorded(odd_subcommands, "a\rb", "Report on a, a carriage return and b.")

    # The root parser reads a word which begins with @ as a file of arguments, before group's parser is given it.
    files_parser = cmd2.Cmd2ArgumentParser(fromfile_prefix_chars="@")
    files_group = _recorded(files_parser.add_subparsers(title="subcommands"), "group", "Report on a group.")
    _recorded(files_group.add_subparsers(title="subcommands"), "@all", "Report on all of the group.", aliases=["all"])

    def __init__(self) -> None:
        super().__init__(terminators=[";", "&"])
        self.ran: str | None = None

    @cmd2.with_argparser(report_parser)
    def do_report(self, args: argparse.Namespace) -> None:
        self.ran = getattr(args, "ran", None)

    @cmd2.with_argparser(owner_parser)
    def do_owner(self, _: argparse.Namespace) -> None:
        pass

    @cmd2.with_argparser(kept_parser, preserve_quotes=True)
    def do_kept(self, args: argparse.Namespace) -> None:
        self.ran = getattr(args, "ran", None)

    @cmd2.with_argparser(odd_parser)
    def do_odd(self, args: argparse.Namespace) -> None:
        self.ran = getattr(args, "ran", None)

    @cmd2.with_argparser(files_parser)
    def do_files(self, args: argparse.Namespace) -> None:
        self.ran = getattr(args, "ran", None)


def test_describing_a_subcommand_whose_name_has_a_space_takes_it_quoted_as_the_prompt_does() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    root = snapshot_api.find_description(snapshot, "report")
    listed = next(command for command in snapshot.commands if command.name == "report")
    assert '"list all"' in listed.subcommands
    for sub in root.subcommands:
        child = snapshot_api.find_description(snapshot, f"report {sub.typed}")
        assert child.summary == sub.summary
    for typed in ('report "list all"', "report 'list all'", 'report "every one"'):
        assert snapshot_api.find_description(snapshot, typed).path == 'report "list all"'  # as it is typed
    # The prompt takes "list" and "all" as two words: the subcommand "all" of "list".
    assert snapshot_api.find_description(snapshot, "report list all").path == "report list all"
    with pytest.raises(snapshot_api.UnknownCommandError, match="quot"):
        snapshot_api.find_description(snapshot, 'report "list all')  # a quotation which is never closed


def test_a_name_which_the_prompt_would_split_or_read_as_syntax_is_served_quoted_and_must_be_typed_so() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)  # whose terminators are ";" and "&"
    paths = {path for path in snapshot.descriptions if path.startswith("report ")}
    assert paths == {
        'report "list all"',
        'report "per|site"',
        'report "a;b"',
        'report "this&that"',
        'report "tab\there"',
        'report "tab      here"',
        "report today's",  # a quotation mark inside a word is part of it, as at the prompt
        "report a'b\"c",
        'report ""',  # the empty name, which the prompt takes only quoted
        "report daily",  # by its alias, since its name cannot be typed
        "report daily summary",
        "report weekly",
        "report show",
        "report list",
        "report list all",
    }
    for path in paths:
        assert snapshot_api.find_description(snapshot, path).path == path  # a path served can be asked for
    # At the prompt these are "report per" piped to "site", "report a" and then "b", and so on.
    for unquoted in ("report per|site", "report a;b", "report this&that", "report tab\there"):
        with pytest.raises(snapshot_api.UnknownCommandError) as raised:
            snapshot_api.find_description(snapshot, unquoted)
        assert (
            '"report" has: "list all", "per|site", "a;b", "this&that", "tab\there", "tab      here", today\'s, a\'b"c, "", '
            "daily, weekly, show, list." in str(raised.value)
        )


def test_usage_for_each_lookup_path_invokes_the_described_subcommand() -> None:
    app = SpacedApp()
    snapshot = snapshot_api.build_snapshot(app, 1)
    for path, description in snapshot.descriptions.items():
        if path.startswith(("report ", "kept ", "odd ", "files ")):
            app.ran = None
            # These commands take no required arguments. The usage prefix includes any necessary --.
            invocation = description.usage.removeprefix("Usage: ").split(" [-h]", 1)[0]
            app.onecmd_plus_hooks(invocation)
            assert app.ran == description.summary, path
            assert snapshot_api.find_description(snapshot, path) is description


def test_a_name_with_quotation_marks_in_it_is_found_as_the_prompt_takes_it() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    for typed, path in (
        ("report today's", "report today's"),
        ('report "today\'s"', "report today's"),  # quoted, which the prompt takes too
        ("report a'b\"c", "report a'b\"c"),
        ("report ''", 'report ""'),
    ):
        assert snapshot_api.find_description(snapshot, typed).path == path
    # At the prompt this is the word 'a' and then the word b"c'.
    with pytest.raises(snapshot_api.UnknownCommandError):
        snapshot_api.find_description(snapshot, "report 'a'b\"c'")


def test_a_subcommand_whose_name_cannot_be_typed_is_served_by_an_alias_which_can() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    daily = next(each for each in snapshot.descriptions["report"].subcommands if each.summary == "Report daily.")
    assert (daily.name, daily.aliases) == ("daily", ())
    assert snapshot.descriptions["report daily"].usage == "Usage: report daily [-h] {summary} ..."
    found = snapshot_api.find_description(snapshot, "report daily summary")
    assert (found.summary, found.usage) == ("Summarize the day.", "Usage: report daily summary [-h]")


def test_usage_help_and_aliases_name_a_subcommand_only_by_the_names_which_can_be_typed() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="report")
    subcommands = parser.add_subparsers(title="subcommands")
    subcommands.add_parser("show", help="Show one report.")
    subcommands.add_parser("a' \"b", help="Report which the prompt cannot take.")
    subcommands.add_parser("d' \"y", aliases=["daily"], help="Report daily.")
    subcommands.add_parser("weekly", aliases=["w' \"k", "wk"], help="Report weekly.")
    report = snapshot_api.describe_parser(parser, "report", "Reports.")["report"]
    assert [(each.name, each.aliases) for each in report.subcommands] == [("show", ()), ("daily", ()), ("weekly", ("wk",))]
    assert report.usage == "Usage: report [-h] {show,daily,weekly,wk} ..."
    for left_out in ("a' \"b", "d' \"y", "w' \"k", "cannot take"):
        assert left_out not in report.help
    assert re.search(r"daily +Report daily\.", report.help)
    assert re.search(r"weekly \(wk\) +Report weekly\.", report.help)
    # The parser which the prompt uses is as it was.
    assert list(parser.get_subparsers_action().choices) == ["show", "a' \"b", "d' \"y", "daily", "weekly", "w' \"k", "wk"]


def test_the_subcommands_of_a_command_which_keeps_its_quotes_are_typed_as_argparse_is_given_them() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    # argparse is given "list all" with its quotation marks, so that is the name it is typed for. No word reaches the
    # subcommand named list all without them.
    assert {path for path in snapshot.descriptions if path.startswith("kept ")} == {'kept "list all"', "kept show"}
    assert [each.name for each in snapshot.descriptions["kept"].subcommands] == ['"list all"', "show"]
    assert snapshot.descriptions["kept"].usage == 'Usage: kept [-h] {"list all",show} ...'
    quoted = snapshot_api.find_description(snapshot, 'kept "list all"')
    assert (quoted.summary, quoted.usage) == ("List all, by a name with quotation marks in it.", 'Usage: kept "list all" [-h]')
    with pytest.raises(snapshot_api.UnknownCommandError):
        snapshot_api.find_description(snapshot, "kept 'list all'")  # argparse is given 'list all', with these quotes
    # A command which takes its quotes off is read as before.
    assert snapshot_api.find_description(snapshot, "report 'list all'").path == 'report "list all"'


def test_subcommands_that_look_like_options_reflect_argparse_reachability(capsys: pytest.CaptureFixture[str]) -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    odd = snapshot.descriptions["odd"]
    # -h is the parent's help option, -x an unknown option, --ver an abbreviation of two options, and -- the end of the
    # options. argparse takes -1 as a negative number, and a lone dash and a name with a space in it as positionals.
    if snapshot_api._subparser_consumes_separator():
        expected = [("-h", ("expand",)), ("-x", ()), ("--ver", ()), ("--", ())]
        assert "-h (expand)" in odd.help
    else:
        expected = [("expand", ())]
        assert re.search(r"expand +Expand, by the name", odd.help)
        for left_out in ("unknown option", "abbreviates", "ends the options"):
            assert left_out not in odd.help
    assert [(each.name, each.aliases) for each in odd.subcommands] == [
        *expected,
        ("-1", ()),
        ("-", ()),
        ("- x", ()),
        ("ab", ()),
    ]
    assert capsys.readouterr().err == ""  # Python 3.11 reports an ambiguous abbreviation with error(), which prints


def test_a_subcommand_name_which_argparse_reads_from_a_file_is_left_out() -> None:
    parser = cmd2.Cmd2ArgumentParser(prog="report", fromfile_prefix_chars="@")
    subcommands = parser.add_subparsers(title="subcommands")
    subcommands.add_parser("@all", aliases=["all"], help="Report on all.")
    subcommands.add_parser("show", help="Show one report.")
    report = snapshot_api.describe_parser(parser, "report", "Reports.")["report"]
    assert [(each.name, each.aliases) for each in report.subcommands] == [("all", ()), ("show", ())]


def test_a_subcommand_name_which_is_not_served_as_it_is_is_left_out() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    odd = snapshot.descriptions["odd"]
    # a\rb would be served as ab, the name of its sibling, and one would hide the other under the same path.
    assert [each.name for each in odd.subcommands].count("ab") == 1
    assert snapshot.descriptions["odd ab"].summary == "Report on ab."
    assert "carriage return" not in odd.help


def test_a_subcommand_name_which_an_ancestor_reads_from_a_file_is_left_out() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    # files has a from-file prefix, and group none, but files reads every word after it first.
    assert [(each.name, each.aliases) for each in snapshot.descriptions["files group"].subcommands] == [("all", ())]


class HiddenSubcommandsApp(cmd2.Cmd):
    """Has vault, whose subcommands were added with help=argparse.SUPPRESS: help and usage leave out all of them."""

    vault_parser = cmd2.Cmd2ArgumentParser()
    vault_parser.add_argument("--all", action="store_true")
    vault_subcommands = vault_parser.add_subparsers(help=argparse.SUPPRESS)
    vault_subcommands.add_parser("secret", help="Show the secret.").add_argument("--token", default="s3cr3t")

    @cmd2.with_argparser(vault_parser)
    def do_vault(self, _: argparse.Namespace) -> None:
        pass


def test_subcommands_whose_help_is_suppressed_together_are_left_out() -> None:
    snapshot = snapshot_api.build_snapshot(HiddenSubcommandsApp(), 1)
    vault = snapshot.descriptions["vault"]
    assert vault.subcommands == ()
    assert [path for path in snapshot.descriptions if path.startswith("vault")] == ["vault"]
    assert vault.usage == "Usage: vault [-h] [--all]"
    assert "secret" not in vault.help
    assert [command.subcommands for command in snapshot.commands if command.name == "vault"] == [()]
    with pytest.raises(snapshot_api.UnknownCommandError):
        snapshot_api.find_description(snapshot, "vault secret")


class EveryNumber:
    """Choices of every whole number from 0. A value is checked at once, but they never end, unlike range(2**32)."""

    def __contains__(self, value: object) -> bool:
        return isinstance(value, int) and value >= 0

    def __iter__(self) -> Iterator[int]:
        for number in itertools.count():
            if number == 100_000:
                raise AssertionError("far more choices were read than are ever listed")
            yield number


def _id_parser() -> cmd2.Cmd2ArgumentParser:
    parser = cmd2.Cmd2ArgumentParser()
    parser.add_argument("id", type=int, choices=EveryNumber(), metavar="ID")
    page = parser.add_argument("--page", type=int, choices=EveryNumber(), metavar="PAGE")
    page.help = "one of %(choices)s"  # which help would read to expand; given after, since add_argument() reads it on 3.14
    parser.add_argument("--color", choices=["red", "green"])
    return parser


class IdApp(cmd2.Cmd):
    """Has get, whose choices never end, and records the arguments it was given."""

    def __init__(self) -> None:
        super().__init__()
        self.given: argparse.Namespace | None = None

    @cmd2.with_argparser(_id_parser)
    def do_get(self, args: argparse.Namespace) -> None:
        self.given = args


def test_no_more_choices_are_read_than_are_listed() -> None:
    app = IdApp()
    get = snapshot_api.build_snapshot(app, 1).descriptions["get"]
    assert get.error is None
    unlisted = "one of a fixed set of values which is not listed here"
    assert get.notes == (f"ID: {unlisted}; type int", f"--page: {unlisted}; type int")
    assert "one of (choices omitted)" in get.help
    assert "{red,green}" in get.help  # choices which help lists need no note
    app.onecmd_plus_hooks("get 4000000000 --page 7")
    assert app.given is not None
    assert (app.given.id, app.given.page) == (4000000000, 7)


def test_first_snapshot_bounds_choices_before_a_subcommand() -> None:
    class PickApp(cmd2.Cmd):
        parser = cmd2.Cmd2ArgumentParser()
        item = parser.add_argument("item", type=int)
        parser.add_subparsers().add_parser("show")
        item.choices = EveryNumber()

        @cmd2.with_argparser(parser)
        def do_pick(self, args: argparse.Namespace) -> None:
            self.poutput(args.item)

    app = PickApp()
    first = snapshot_api.build_snapshot(app, 1)
    assert first.descriptions["pick"].error is None
    assert first.descriptions["pick"].notes == ("item: one of a fixed set of values which is not listed here; type int",)
    assert first.descriptions["pick show"].usage == "Usage: pick item show [-h]"
    assert run_cmd(app, "pick 4000000000 show") == (["4000000000"], [])


class SynonymApp(cmd2.Cmd):
    """Has orate, the function of speak under a second name, which cmd2 gives the parser of speak, prog and all."""

    speak_parser = cmd2.Cmd2ArgumentParser(description="Speak.")
    speak_parser.add_argument("-r", "--repeat", type=int)
    speak_parser.add_subparsers(title="subcommands").add_parser("loudly", help="Speak loudly.")

    def __init__(self) -> None:
        super().__init__(multiline_commands=["orate"])

    @cmd2.with_argparser(speak_parser)
    def do_speak(self, _: argparse.Namespace) -> None:
        pass

    do_orate = do_speak


def test_a_command_which_is_another_commands_function_is_described_by_its_own_name() -> None:
    app = SynonymApp()
    snapshot = snapshot_api.build_snapshot(app, 1)
    for name in ("speak", "orate"):
        assert snapshot.descriptions[name].usage == f"Usage: {name} [-h] [-r REPEAT] {{loudly}} ..."
        assert snapshot.descriptions[name].help.startswith(f"Usage: {name} [-h]")
        assert snapshot.descriptions[f"{name} loudly"].usage == f"Usage: {name} loudly [-h]"
    assert app.command_parsers.get(app.do_orate).prog == "speak"  # the parser which the prompt uses is as it was


def _power_parser() -> cmd2.Cmd2ArgumentParser:
    """A parser whose choices are iterators, which argparse reads up to the value given each time it checks one.

    argparse reads them itself, when the argument is added, where it has no metavar, or on Python 3.14 and later a help
    with %(choices)s in it. So each has a metavar, and the help of --fan is given after it is added.
    """
    parser = cmd2.Cmd2ArgumentParser()
    parser.add_argument("mode", choices=iter(["on", "off"]), metavar="MODE")
    fan = parser.add_argument("--fan", choices=iter(["slow", "fast"]), metavar="SPEED")
    fan.help = "one of %(choices)s"  # which help would read the choices to expand
    return parser


class PowerApp(cmd2.Cmd):
    """Has power, whose choices are iterators, and records the arguments it was given."""

    def __init__(self) -> None:
        super().__init__()
        self.given: argparse.Namespace | None = None

    @cmd2.with_argparser(_power_parser)
    def do_power(self, args: argparse.Namespace) -> None:
        self.given = args


def test_describing_choices_which_are_an_iterator_leaves_them_to_argparse() -> None:
    app = PowerApp()
    app.onecmd_plus_hooks("power on --fan slow")
    snapshot = snapshot_api.build_snapshot(app, 1)
    app.onecmd_plus_hooks("power off --fan fast")  # what argparse has left of each iterator
    assert app.given is not None
    assert (app.given.mode, app.given.fan) == ("off", "fast")
    power = snapshot.descriptions["power"]
    unlisted = "one of a fixed set of values which is not listed here"
    assert power.notes == (f"MODE: {unlisted}", f"--fan: {unlisted}")
    assert "one of (choices omitted)" in power.help
    assert power.usage == "Usage: power [-h] [--fan SPEED] MODE"


def test_help_says_when_there_is_no_description() -> None:
    snapshot = snapshot_api.failed_snapshot(1, "RuntimeError: a defect")
    for command in ("", "help"):
        with pytest.raises(snapshot_api.DescriptionUnavailableError, match="RuntimeError: a defect"):
            snapshot_api.answer_help(snapshot, command)


def test_a_subcommand_which_no_spelling_gets_through_the_prompt_whole_is_left_out() -> None:
    app = SpacedApp()
    snapshot = snapshot_api.build_snapshot(app, 1)
    # Its name has both quotation marks and a space: the prompt splits every spelling of it.
    name, summary = "a' \"b", "Report which the prompt cannot take."
    for typed in (name, f'"{name}"', f"'{name}'"):
        app.ran = None
        app.onecmd_plus_hooks(f"report {typed}")
        assert app.ran != summary
    assert name not in {subcommand.name for subcommand in snapshot.descriptions["report"].subcommands}
    assert not [d for d in snapshot.descriptions.values() if d.summary == summary]


def test_usage_and_help_name_each_subcommand_as_it_is_typed() -> None:
    app = SpacedApp()
    snapshot = snapshot_api.build_snapshot(app, 1)
    spaced = snapshot.descriptions['report "list all"']
    assert spaced.usage == 'Usage: report "list all" [-h]'
    assert spaced.help.startswith(spaced.usage)
    assert snapshot.descriptions["report list all"].usage == "Usage: report list all [-h]"  # the other one
    assert snapshot.descriptions['report "per|site"'].usage == 'Usage: report "per|site" [-h]'
    # Help would make the tab spaces, as many as reach the next tab stop: here, the name of the sibling with six.
    tabbed = snapshot.descriptions['report "tab\there"']
    assert tabbed.usage == 'Usage: report "tab\there" [-h]'
    assert tabbed.help.startswith(tabbed.usage)
    assert snapshot.descriptions['report "tab      here"'].usage == 'Usage: report "tab      here" [-h]'
    assert snapshot.descriptions['report ""'].usage == 'Usage: report "" [-h]'
    assert snapshot.descriptions["report today's"].usage == "Usage: report today's [-h]"
    # A positional before the subcommands stays where argparse puts it, at every depth.
    assert snapshot.descriptions['owner "list all"'].usage == 'Usage: owner name "list all" [-h] {x y} ...'
    assert snapshot.descriptions['owner "list all" "x y"'].usage == 'Usage: owner name "list all" "x y" [-h]'
    # The parsers which the prompt uses are as they were.
    func = app.get_command_func("report")
    assert func is not None
    parser = app.command_parsers.get(func)
    assert parser is not None
    assert parser.get_subparsers_action().choices["list all"].prog == "report list all"


def test_describing_takes_the_first_word_as_the_prompt_does_as_the_name_of_a_command() -> None:
    snapshot = snapshot_api.build_snapshot(SpacedApp(), 1)
    # The prompt refuses each: a quoted word is not the name of a command, nor is the path of a subcommand.
    for typed in ('"report list" all', '"report" "list all"', "'report' show", '"report list all"'):
        with pytest.raises(snapshot_api.UnknownCommandError, match="There is no command"):
            snapshot_api.find_description(snapshot, typed)


def test_describing_a_suppressed_subcommand_is_an_error_as_for_a_hidden_command() -> None:
    snapshot = snapshot_api.build_snapshot(SnapshotApp(), 3)
    account = next(command for command in snapshot.commands if command.name == "account")
    assert set(account.subcommands) == {"list", "show"}
    for missing in ("account purge", "account wipe"):
        with pytest.raises(snapshot_api.UnknownCommandError) as raised:
            snapshot_api.find_description(snapshot, missing)
        assert set(re.findall(r"\w+", str(raised.value).partition(" has: ")[2])) == {"list", "show"}


class ExtraCommands(cmd2.CommandSet):
    def do_extra(self, _: cmd2.Statement) -> None:
        """A command which comes and goes."""


def test_commands_in_a_base_constructor_run_before_the_first_snapshot() -> None:
    class ExistingApp(cmd2.Cmd):
        def __init__(self) -> None:
            super().__init__(allow_cli_args=False, mcp_port=0)
            self.onecmd_plus_hooks("alias create usage help")

    app = ExistingApp()
    assert app.aliases["usage"] == "help"
    assert app._mcp.mcp_snapshot.generation == 0
    app._mcp.mcp_port = None  # Exercise snapshot publication without a listener.
    app.mcp_start()
    assert app._mcp.mcp_snapshot.generation == 1
    assert snapshot_api.Alias("usage", "help") in app._mcp.mcp_snapshot.aliases


def _snapshot_only(app: cmd2.Cmd, leave_out=()) -> None:
    """Exercise publication without binding a port or requiring the optional SDK."""
    app._mcp = server_api.McpServer(app, port=None, name="Test application", leave_out=leave_out)


class RebuildApp(cmd2.Cmd):
    """Counts starts and stops, and has commands which change which commands there are."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(allow_cli_args=False, multiline_commands=["multi"], **kwargs)
        if self._mcp is None:
            _snapshot_only(self, kwargs.get("mcp_leave_out", ()))
        self.extra = ExtraCommands()
        self.starts = 0
        self.stops = 0
        self.disable_command("gated", "not now")

    def mcp_start(self) -> None:
        self.starts += 1
        super().mcp_start()

    def mcp_stop(self) -> None:
        self.stops += 1
        super().mcp_stop()

    def do_load(self, _: cmd2.Statement) -> None:
        self.register_command_set(self.extra)

    def do_unload(self, _: cmd2.Statement) -> None:
        self.unregister_command_set(self.extra)

    def do_gated(self, _: cmd2.Statement) -> None:
        """Disabled until something enables it."""

    def do_multi(self, statement: cmd2.Statement) -> None:
        """A multiline command."""

    def do_fail(self, _: cmd2.Statement) -> None:
        raise cmd2.exceptions.PassThroughException(wrapped_ex=RuntimeError("out of the command"))


def _listed(app: Any) -> set[str]:
    """The names of the commands the application's latest snapshot lists."""
    return _names(app._mcp.mcp_snapshot)


def test_rebuilt_when_a_command_registers_and_unregisters_a_command_set() -> None:
    app = RebuildApp()
    app.mcp_start()
    first = app._mcp.mcp_snapshot.generation
    app.onecmd_plus_hooks("load")
    assert "extra" in _listed(app)
    assert app._mcp.mcp_snapshot.generation == first + 1
    app.onecmd_plus_hooks("unload")
    assert "extra" not in _listed(app)
    assert app._mcp.mcp_snapshot.generation == first + 2


def test_a_script_publishes_once(tmp_path: Path) -> None:
    script = tmp_path / "script.txt"
    script.write_text("# a comment\nload\n\nunload\n", encoding="utf-8")
    app = RebuildApp()
    app.mcp_start()
    first = app._mcp.mcp_snapshot.generation
    app.onecmd_plus_hooks(f"run_script {su.quote(str(script))}")
    assert app._mcp.mcp_snapshot.generation == first + 1
    assert "extra" not in _listed(app)
    assert app._mcp._mcp_depth == 0


@pytest.mark.parametrize("line", ["", 'echo "no closing quote'])
def test_a_blank_line_and_a_syntax_error_publish_once(line: str) -> None:
    app = RebuildApp()
    app.mcp_start()
    first = app._mcp.mcp_snapshot.generation
    app.onecmd_plus_hooks(line)
    assert (app._mcp.mcp_snapshot.generation, app._mcp._mcp_depth) == (first + 1, 0)


@pytest.mark.parametrize("registered", ["during construction", "after"])
def test_a_finalization_hook_which_raises_once_does_not_freeze_the_description(registered: str) -> None:
    calls = []

    def hook(data: cmd2.plugin.CommandFinalizationData) -> cmd2.plugin.CommandFinalizationData:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("once")
        return data

    class RegistersEarly(cmd2.Cmd):
        """Register a hook before the server starts."""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            if registered == "during construction":
                self.register_cmdfinalization_hook(hook)

    class HookApp(RegistersEarly):
        def __init__(self) -> None:
            super().__init__(allow_cli_args=False)
            _snapshot_only(self)
            self.extra = ExtraCommands()

        def do_load(self, _: cmd2.Statement) -> None:
            self.register_command_set(self.extra)

    app = HookApp()
    if registered == "after":
        app.register_cmdfinalization_hook(hook)
    app.mcp_start()
    app.onecmd_plus_hooks("help")  # the hook raises; cmd2 reports it and carries on
    assert app._mcp._mcp_depth == 0
    app.onecmd_plus_hooks("load")
    assert "extra" in _listed(app)


def test_a_command_which_raises_out_still_publishes() -> None:
    app = RebuildApp()
    app.mcp_start()
    first = app._mcp.mcp_snapshot.generation
    with pytest.raises(RuntimeError, match="out of the command"):
        app.onecmd_plus_hooks("fail")
    assert (app._mcp.mcp_snapshot.generation, app._mcp._mcp_depth) == (first + 1, 0)


def test_arguments_are_passed_through_unchanged() -> None:
    app = RebuildApp()
    before = len(app.history)
    assert app.onecmd_plus_hooks("help", add_to_history=False, py_bridge_call=True) is False
    assert len(app.history) == before


@pytest.mark.parametrize("moment", ["mcp_start", "the start of cmdloop", "the end of a command"])
def test_every_rebuild_is_protected_from_ctrl_c(moment: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app = RebuildApp(stdin=io.StringIO(""))  # cmd2 runs its _eof command at the end of the input, and quits
    if moment == "the end of a command":
        app.mcp_start()
    protected = []
    build = app._mcp._mcp_build
    monkeypatch.setattr(app._mcp, "_mcp_build", lambda: (protected.append(bool(app.sigint_protection)), build())[1])
    if moment == "mcp_start":
        app.mcp_start()
    elif moment == "the start of cmdloop":
        app.cmdloop()
    else:
        app.onecmd_plus_hooks("help")
    # cmdloop() builds the first description, then one more when _eof ends.
    assert protected == ([True, True] if moment == "the start of cmdloop" else [True])
    assert not app.sigint_protection


@pytest.mark.usefixtures("signal_handlers_restored")
def test_a_keyboard_interrupt_from_the_first_build_leaves_the_loop_and_still_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    app = RebuildApp()
    monkeypatch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        app.cmdloop()  # the first build is in _cmdloop(), after cmd2's cmdloop() has installed its handlers
    assert (app.starts, app.stops, app._mcp._mcp_loops, app._mcp._mcp_starting) == (1, 1, 0, False)


@pytest.mark.parametrize("already_active", [False, True])
def test_interrupted_manual_start_preserves_previous_publication_state(already_active, monkeypatch) -> None:
    app = RebuildApp()
    if already_active:
        app.mcp_start()
    previous = app._mcp.mcp_snapshot
    with monkeypatch.context() as patch:
        patch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            app.mcp_start()

    assert app._mcp.mcp_snapshot is previous
    app.onecmd_plus_hooks("load")
    assert ("extra" in _listed(app)) == already_active


def test_a_build_which_fails_keeps_the_previous_snapshot_and_is_reported_once(monkeypatch, capsys) -> None:
    app = RebuildApp()
    app.mcp_start()
    previous = app._mcp.mcp_snapshot
    monkeypatch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=RuntimeError("a defect")))
    for _ in range(3):
        app.onecmd_plus_hooks("help")
    assert app._mcp.mcp_snapshot.commands is previous.commands
    assert app._mcp.mcp_snapshot.generation == previous.generation
    assert app._mcp.mcp_snapshot.built_at == previous.built_at
    assert capsys.readouterr().err.count("a defect") == 1


def test_a_build_failure_is_kept_until_a_build_succeeds_and_is_reported_again_if_it_returns(monkeypatch, capsys) -> None:
    app = RebuildApp()
    app.mcp_start()
    good = app._mcp.mcp_snapshot
    assert app._mcp.mcp_build_error is None
    build = app._mcp._mcp_build
    monkeypatch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=RuntimeError("a defect")))
    app.onecmd_plus_hooks("help")

    def answers() -> tuple[str, ...]:
        snapshot = app._mcp.mcp_snapshot
        return (snapshot_api.answer_help(snapshot), snapshot_api.answer_help(snapshot, "help"))

    out_of_date = "The description is out of date: "
    assert all(answer.startswith(f"{out_of_date}RuntimeError: a defect\n\n") for answer in answers())
    assert app._mcp.mcp_snapshot.descriptions is good.descriptions
    assert "a defect" in app._mcp.mcp_build_error  # and the server knows that it is stale
    monkeypatch.setattr(app._mcp, "_mcp_build", build)
    app.onecmd_plus_hooks("help")
    assert app._mcp.mcp_build_error is None
    assert not any(out_of_date in answer for answer in answers())
    assert app._mcp.mcp_snapshot.generation == good.generation + 1
    monkeypatch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=RuntimeError("a defect")))
    app.onecmd_plus_hooks("help")
    assert capsys.readouterr().err.count("a defect") == 2  # once for each time it began to fail


def test_a_first_build_which_fails_publishes_an_empty_snapshot_with_the_error(monkeypatch) -> None:
    app = RebuildApp()
    monkeypatch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=RuntimeError("a defect")))
    app.mcp_start()
    assert app._mcp.mcp_snapshot.commands == ()
    assert "a defect" in app._mcp.mcp_snapshot.error


def test_a_changed_build_failure_is_served_until_the_first_success(monkeypatch) -> None:
    app = RebuildApp()
    errors = [ValueError("first"), RuntimeError("second"), RuntimeError("second")]
    monkeypatch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=errors))
    app.mcp_start()
    first = app._mcp.mcp_snapshot
    app.onecmd_plus_hooks("help")
    second = app._mcp.mcp_snapshot
    assert second.generation == first.generation + 1
    assert second.error == app._mcp.mcp_build_error == "RuntimeError: second"
    with pytest.raises(snapshot_api.DescriptionUnavailableError, match="RuntimeError: second"):
        snapshot_api.answer_help(second)
    app.onecmd_plus_hooks("help")
    assert app._mcp.mcp_snapshot is second


def test_a_command_which_cannot_be_described_is_reported_once(capsys) -> None:
    class BrokenApp(RebuildApp):
        @cmd2.with_argparser(_raises_boom)  # the parser factory of Task 4 which raises RuntimeError("boom")
        def do_broken(self, _: argparse.Namespace) -> None:
            """A command whose parser cannot be built."""

    app = BrokenApp()
    app.mcp_start()
    for _ in range(3):
        app.onecmd_plus_hooks("help")
    assert capsys.readouterr().err.count("boom") == 1
    assert "1 of them could not be described: broken" in app.mcp_status()


def test_the_server_leaves_out_the_commands_it_is_told_to() -> None:
    app = RebuildApp(mcp_leave_out=["shell"])
    app.mcp_start()
    app.onecmd_plus_hooks("load")
    assert "shell" not in _listed(app)
    assert "extra" in _listed(app)


class PromptApp(RebuildApp):
    """Records what is published each time cmd2 is about to prompt."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.at_prompts: list[tuple[int, int, frozenset[str]]] = []  # depth, generation, names

    def _read_raw_input(self, *args, **kwargs):
        before_read = kwargs.get("pre_run")
        if before_read is not None:

            def record_prompt():
                before_read()
                self.at_prompts.append((self._mcp._mcp_depth, self._mcp.mcp_snapshot.generation, frozenset(_listed(self))))

            kwargs["pre_run"] = record_prompt
        return super()._read_raw_input(*args, **kwargs)


class LoopApp(PromptApp):
    """Records what each outermost command left published, and has commands which run other commands."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.at_ends: list[tuple[str, int, frozenset[str]]] = []  # line, generation, names
        self.seen: dict[str, Any] = {}  # what the commands below saw while they ran

    def onecmd_plus_hooks(self, line: str, *args: Any, **kwargs: Any) -> bool:
        try:
            return super().onecmd_plus_hooks(line, *args, **kwargs)
        finally:
            if self._mcp._mcp_depth == 0:
                self.at_ends.append((line, self._mcp.mcp_snapshot.generation, frozenset(_listed(self))))

    def do_outer(self, _: cmd2.Statement) -> None:
        """Enable gated, run a multiline command which needs a second line, and disable gated again."""
        self.seen["outer began"] = (len(self.at_prompts), self._mcp.mcp_snapshot.generation)
        self.enable_command("gated")
        self.onecmd_plus_hooks("multi one")
        self.disable_command("gated", "not now")
        self.seen["outer ended"] = len(self.at_prompts)

    def do_inner(self, _: cmd2.Statement) -> None:
        """Run a command loop inside this command."""
        self.cmdloop()
        self.seen["inner loop returned"] = (self._mcp._mcp_loops, frozenset(_listed(self)))


class PreloopApp(LoopApp):
    """Disables help in preloop(): after the server has started, and before the first description is built."""

    def preloop(self) -> None:
        super().preloop()
        self.disable_command("help", "not now")


class ChangesHelpBeforeSuper(PromptApp):
    """Disables help before its first prompt and enables it before its second, each before super().pre_prompt()."""

    def pre_prompt(self) -> None:
        if len(self.at_prompts) == 0:
            self.disable_command("help", "not now")
        elif len(self.at_prompts) == 1:
            self.enable_command("help")
        super().pre_prompt()


# The same condition and reason as tests/test_cmd2.py::test_pre_prompt_running_loop.
needs_a_pipe_prompt = pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)


@contextlib.contextmanager
def piped(app: cmd2.Cmd) -> Iterator[PipeInput]:
    """Give the application a prompt session on a pipe, as tests/test_cmd2.py::test_pre_prompt_running_loop does."""
    with create_pipe_input() as pipe_input:
        app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
            history=app.main_session.history,
            completer=app.main_session.completer,
        )
        yield pipe_input


def type_lines(pipe_input: PipeInput, *lines: str) -> None:
    """Type the lines, then end the input: a test which goes wrong then ends, instead of waiting for more."""
    pipe_input.send_text("".join(f"{line}\n" for line in lines))
    pipe_input.close()


@pytest.fixture
def signal_handlers_restored() -> Iterator[None]:
    """Put back the handlers which cmd2's cmdloop() installs, and does not restore when an exception leaves it."""
    signums = [signal.SIGINT] if sys.platform.startswith("win") else [signal.SIGINT, signal.SIGHUP, signal.SIGTERM]
    saved = {signum: signal.getsignal(signum) for signum in signums}
    yield
    for signum, handler in saved.items():
        signal.signal(signum, handler)


@needs_a_pipe_prompt
def test_preloop_which_disables_a_command_is_seen_at_the_first_prompt() -> None:
    app = PreloopApp()
    with piped(app) as pipe_input:
        type_lines(pipe_input, "quit")
        app.cmdloop()
    depth, _, names = app.at_prompts[0]
    assert "help" not in names
    assert depth == 0


@needs_a_pipe_prompt
def test_pre_prompt_override_which_changes_commands_before_super() -> None:
    app = ChangesHelpBeforeSuper()
    with piped(app) as pipe_input:
        type_lines(pipe_input, "help", "quit")
        app.cmdloop()
    assert "help" not in app.at_prompts[0][2]
    assert "help" in app.at_prompts[1][2]


@needs_a_pipe_prompt
def test_real_prompt_publishes_changes_made_after_super_returns() -> None:
    class ChangesHelpAfterSuper(PromptApp):
        def pre_prompt(self) -> None:
            super().pre_prompt()
            self.disable_command("help", "not now")

    app = ChangesHelpAfterSuper()
    with piped(app) as pipe_input:
        type_lines(pipe_input, "quit")
        app.cmdloop()
    assert "help" not in app.at_prompts[0][2]


@needs_a_pipe_prompt
def test_nothing_is_published_at_a_continuation_prompt() -> None:
    app = LoopApp()
    with piped(app) as pipe_input:
        type_lines(pipe_input, "outer", "two;", "quit")
        app.cmdloop()
    began, before = app.seen["outer began"]
    ended = app.seen["outer ended"]
    during = app.at_prompts[began:ended]
    assert len(during) == 1  # the continuation prompt of "multi one", run by outer
    assert all(depth > 0 and generation == before for depth, generation, _ in during)
    [(_, at_end, listed_at_end)] = [entry for entry in app.at_ends if entry[0] == "outer"]
    assert "gated" not in listed_at_end
    assert not any("gated" in names for _, _, names in app.at_prompts)
    assert app.at_prompts[began - 1][:2] == (0, before)  # the top-level prompt before outer published this one,
    assert before == 2  # which raised the generation 1 built once preloop() had returned,
    assert app.at_prompts[ended][:2] == (0, at_end + 1)  # and the one after outer raised outer's


@needs_a_pipe_prompt
def test_a_multiline_command_at_the_top_level_publishes_at_its_end() -> None:
    app = LoopApp()
    with piped(app) as pipe_input:
        type_lines(pipe_input, "multi one", "two", "three;", "quit")
        app.cmdloop()
    before, first_continuation, second_continuation, after = app.at_prompts
    assert before[:2] == (0, 2)  # one rise at the prompt before it, above the generation 1 built after preloop()
    generation = before[1]
    assert first_continuation[:2] == second_continuation[:2] == (1, generation)  # none at its two continuation prompts
    assert app.at_ends[0][:2] == ("multi one", generation + 1)  # one when it ends
    assert after[:2] == (0, generation + 2)


class ReadsRecorded(io.StringIO):
    """Input which is not a terminal, and records what the application served each time cmd2 read a line of it."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.app: Any = None
        self.at_reads: list[snapshot_api.Snapshot] = []

    def readline(self, *args: Any) -> str:
        self.at_reads.append(self.app._mcp.mcp_snapshot)
        return super().readline(*args)


class StartsUp(PreloopApp):
    """Runs a command in preloop(), before it disables help, and records what was served when preloop() returned."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.at_preloop_ends: list[snapshot_api.Snapshot] = []

    def preloop(self) -> None:
        self.onecmd_plus_hooks("history")  # a command run while the application starts
        super().preloop()
        self.at_preloop_ends.append(self._mcp.mcp_snapshot)


class LoopsInPreloop(RebuildApp):
    """Runs a command loop of its own in its first preloop(), then disables shell, recording what was served then."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.preloops = 0
        self.served_after_the_inner_loop: snapshot_api.Snapshot | None = None

    def preloop(self) -> None:
        self.preloops += 1
        if self.preloops == 1:
            self.cmdloop()  # an inner loop, while the outer one starts
            self.served_after_the_inner_loop = self._mcp.mcp_snapshot
            self.disable_command("shell", "not now")


def test_a_loop_run_inside_preloop_does_not_end_the_start() -> None:
    app = LoopsInPreloop(stdin=io.StringIO("help\nquit\nquit\n"))  # the inner loop runs help and quit
    app.cmdloop()
    during = app.served_after_the_inner_loop
    assert during is not None
    assert (during.commands, during.error) == ((), "The description has not been built yet.")
    assert "shell" not in _listed(app)
    assert (app.starts, app.stops, app._mcp._mcp_loops, app._mcp._mcp_starting) == (1, 1, 0, False)


def test_nothing_is_described_until_preloop_has_returned_when_input_is_not_a_terminal() -> None:
    stdin = ReadsRecorded("help -v\nquit\n")
    app = StartsUp(stdin=stdin)
    stdin.app = app
    app.cmdloop()
    [during] = app.at_preloop_ends
    assert (during.commands, during.error) == ((), "The description has not been built yet.")
    first_read = stdin.at_reads[0]
    assert first_read.error is None
    assert "help" not in _names(first_read)  # which preloop() disabled, after the server had started


def test_a_second_loop_serves_nothing_from_before_its_own_preloop() -> None:
    app = StartsUp(stdin=io.StringIO("quit\nquit\n"))
    app.cmdloop()
    last = app._mcp.mcp_snapshot
    assert last.error is None
    app.cmdloop()
    second = app.at_preloop_ends[1]
    assert (second.commands, second.error) == ((), "The description has not been built yet.")
    assert second.generation == last.generation + 1


def test_new_loop_clears_the_previous_loops_build_error(monkeypatch: pytest.MonkeyPatch) -> None:
    app = StartsUp(stdin=io.StringIO("quit\nquit\n"))
    with monkeypatch.context() as patch:
        patch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=RuntimeError("previous failure")))
        app.cmdloop()
    last = app._mcp.mcp_snapshot
    assert last.error == "RuntimeError: previous failure"
    observed = []
    monkeypatch.setattr(app, "preloop", lambda: observed.append((app._mcp.mcp_snapshot, app._mcp.mcp_build_error)))
    app.cmdloop()
    [(during, build_error)] = observed
    assert (during.error, build_error) == ("The description has not been built yet.", None)
    assert during.generation == last.generation + 1
    assert app._mcp.mcp_snapshot.error is None


def test_a_second_loop_whose_first_build_fails_serves_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    app = RebuildApp(stdin=io.StringIO("quit\n"))
    app.cmdloop()
    monkeypatch.setattr(app._mcp, "_mcp_build", mock.Mock(side_effect=RuntimeError("a defect")))
    app.stdin = io.StringIO("quit\n")
    app.cmdloop()
    assert app._mcp.mcp_snapshot.commands == ()
    assert app._mcp.mcp_snapshot.error == "RuntimeError: a defect"  # not that the description has not been built yet


def test_preloop_which_disables_a_command_is_seen_when_input_is_not_a_terminal() -> None:
    app = PreloopApp(stdin=io.StringIO("help -v\nquit\n"))
    app.cmdloop()
    assert app.at_prompts == []  # pre_prompt() was never called
    line, _, names = app.at_ends[0]
    assert line == "help -v"
    assert "help" not in names


@pytest.mark.usefixtures("signal_handlers_restored")
def test_an_exception_which_escapes_the_loop_still_stops_once() -> None:
    class FailsInPreloop(RebuildApp):
        def preloop(self) -> None:
            raise RuntimeError("in preloop")

    app = FailsInPreloop()
    with pytest.raises(RuntimeError, match="in preloop"):
        app.cmdloop()
    assert (app.starts, app.stops) == (1, 1)
    assert app._mcp._mcp_loops == 0
    app.mcp_stop()  # again: nothing is raised
    RebuildApp().mcp_stop()  # with no start: nothing is raised


def test_only_the_outermost_cmdloop_starts_and_stops() -> None:
    app = LoopApp(stdin=io.StringIO("inner\nload\nquit\nquit\n"))
    app.cmdloop()
    assert (app.starts, app.stops) == (1, 1)
    loops, listed_then = app.seen["inner loop returned"]
    assert loops == 1  # the outer loop's, which is still running
    assert "extra" not in listed_then  # nothing is published while inner is in progress
    line, _, names = app.at_ends[0]
    assert line == "inner"
    assert "extra" in names


def test_cmdloop_twice_starts_and_stops_twice() -> None:
    app = RebuildApp(stdin=io.StringIO("quit\nquit\n"))
    app.cmdloop()
    app.cmdloop()
    assert (app.starts, app.stops) == (2, 2)


def test_cmdloop_in_an_embedded_command_preserves_the_manually_started_server() -> None:
    app = LoopApp(stdin=io.StringIO("load\nquit\n"))
    app.mcp_start()
    try:
        previous = app._mcp.mcp_snapshot
        app.onecmd_plus_hooks("inner")
        assert app.seen["inner loop returned"] == (0, frozenset(_names(previous)))
        assert (app.starts, app.stops) == (1, 0)
        assert app._mcp.mcp_snapshot.generation == previous.generation + 1
        assert "extra" in _listed(app)
    finally:
        app.mcp_stop()


def test_manually_started_listener_survives_a_top_level_cmdloop(sdk) -> None:
    app = cmd2.Cmd(
        mcp_port=0, mcp_leave_out="shell", allow_cli_args=False, stdin=io.StringIO("alias create usage help\nquit\n")
    )
    try:
        app.mcp_start()
        url = app.mcp_url
        assert url is not None
        app.cmdloop()
        assert app.mcp_url == url
        answer = ask(url, "help")
        assert "shell" not in names_listed(answer)
        assert "\nAliases:\n  usage = help\n" in answer["text"][0]
    finally:
        app.mcp_stop()
    stopped = app._mcp.mcp_snapshot
    app.onecmd_plus_hooks("alias delete usage")
    assert app._mcp.mcp_snapshot is stopped


def test_a_reader_always_sees_a_whole_snapshot() -> None:
    app = RebuildApp()
    app.mcp_start()
    loaded = {app._mcp.mcp_snapshot.generation: False}  # each generation, and whether it followed a load
    seen: set[tuple[int, bool]] = set()  # each generation the reader saw, and whether extra was listed
    done = threading.Event()

    def read() -> None:
        # The wait lets go of the GIL. A reader which never did would slow each build down many times over.
        while not done.wait(0.0005):
            snapshot = app._mcp.mcp_snapshot
            seen.add((snapshot.generation, "extra" in commands_in(snapshot_api.answer_help(snapshot))))

    with ThreadPoolExecutor(max_workers=1) as executor:
        reading = executor.submit(read)
        try:
            # Each rebuild describes every command, so this is the slowest test of the suite: on a slow CI runner, 100
            # rounds took over a minute. 20 still give the reader dozens of generations to read while they change.
            for _ in range(20):
                for line in ("load", "unload"):
                    app.onecmd_plus_hooks(line)
                    loaded[app._mcp.mcp_snapshot.generation] = line == "load"
        finally:
            done.set()
        reading.result()  # raises whatever the reader raised
    assert len({generation for generation, _ in seen}) > 1  # it read while the description changed
    assert all(listed is loaded[generation] for generation, listed in seen)


WATCHED = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi", "mcp", "mcp.server.streamable_http_manager")


def logging_state() -> dict[str, tuple[tuple[logging.Handler, ...], int, bool]]:
    """The handlers, level and propagate of every logger the server could touch."""
    return {
        name: (tuple(logging.getLogger(name).handlers), logging.getLogger(name).level, logging.getLogger(name).propagate)
        for name in WATCHED
    }


@pytest.fixture(autouse=True)
def no_hold_on_the_logging_is_left() -> Iterator[None]:
    """After each test, no run holds the logging. A hold which was left is let go first, so the next test starts clean."""
    yield
    left = server_api._shared_logging.holds
    for _ in range(left):
        server_api._shared_logging.release()
    assert left == 0, f"the test left {left} hold(s) on the logging"


def test_shared_logging_makes_its_changes_once_and_puts_them_back() -> None:
    before = logging_state()
    server_api._shared_logging.take()
    during = logging_state()
    for name in server_api.LIBRARY_LOGGERS:
        assert during[name][2] is False  # propagate
        assert len(during[name][0]) == len(before[name][0]) + 1
        assert during[name][1] == before[name][1]  # the level is not touched
    assert during[""] == before[""]
    server_api._shared_logging.take()
    assert logging_state() == during  # a second hold changes nothing more
    server_api._shared_logging.release()
    assert logging_state() == during  # the first to let go puts nothing back
    server_api._shared_logging.release()
    assert logging_state() == before
    server_api._shared_logging.release()  # redundant cleanup must leave the application's logging intact
    assert logging_state() == before
    assert server_api._shared_logging.holds == 0


def test_shared_logging_keeps_records_from_the_root_and_from_the_handler_of_last_resort(capsys) -> None:
    root_saw = []
    handler = logging.Handler()
    handler.emit = root_saw.append
    logging.getLogger().addHandler(handler)
    earlier = server_api._shared_logging.records()
    server_api._shared_logging.take()
    try:
        logging.getLogger("uvicorn.error").error("from the server")
        logging.getLogger("mcp.server.lowlevel").warning("from the sdk")
        logging.getLogger("the.application").error("from the application")
    finally:
        server_api._shared_logging.release()
        logging.getLogger().removeHandler(handler)
    assert [record.getMessage() for record in root_saw] == ["from the application"]
    # Only this test's records: one which another test left need not be one whose message can be formatted.
    kept_here = [record for record in server_api._shared_logging.records() if all(record is not old for old in earlier)]
    assert {"from the server", "from the sdk"} <= {record.getMessage() for record in kept_here}
    assert capsys.readouterr().err == ""


def test_shared_logging_leaves_the_applications_own_handlers_alone() -> None:
    own_saw = []
    own = logging.Handler()
    own.emit = own_saw.append
    logger = logging.getLogger("mcp.server.streamable_http_manager")
    logger.addHandler(own)
    try:
        server_api._shared_logging.take()
        logger.warning("asked for")
        assert own in logger.handlers
        server_api._shared_logging.release()
        assert own in logger.handlers
    finally:
        logger.removeHandler(own)
    assert [record.getMessage() for record in own_saw] == ["asked for"]


def test_root_logger_left_alone_when_it_has_no_handler() -> None:
    root = logging.getLogger()
    saved, root.handlers = root.handlers, []
    try:
        level = root.level
        with server_api._root_logger_left_alone():
            logging.basicConfig(level=logging.INFO)  # what MCPServer() does
        assert (root.handlers, root.level) == ([], level)
    finally:
        root.handlers = saved


def test_shared_logging_release_is_safe_from_two_threads() -> None:
    before = logging_state()
    for _ in range(200):
        server_api._shared_logging.take()
        server_api._shared_logging.take()
        threads = [threading.Thread(target=server_api._shared_logging.release) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert logging_state() == before


def test_shared_logging_records_are_copied_under_the_handlers_lock() -> None:
    """A server's thread appends a record while holding the handler's lock; the copy waits for it to finish."""
    handler = server_api._shared_logging._handler
    handler.acquire()
    held = True
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            copying = executor.submit(server_api._shared_logging.records)
            with pytest.raises(TimeoutError):
                copying.result(timeout=0.2)
            handler.release()
            held = False
            assert isinstance(copying.result(timeout=10), list)
    finally:
        if held:
            handler.release()


# ---------------------------------------------------------------------------------------------------------------------
# The server itself. These tests need the MCP SDK: "uv run --extra mcp pytest ...".
# ---------------------------------------------------------------------------------------------------------------------


def _require_sdk() -> None:
    """Skip the test where version 2 of the MCP SDK is not installed, unless this run exists to run it.

    mcp.server.mcpserver is new in version 2, and the example imports it, so it is what is asked for: "mcp" alone would
    let version 1 through, and the test would fail when the server started instead of being skipped.
    """
    if os.environ.get("CMD2_MCP_TESTS_NEED_SDK"):
        import mcp.server.mcpserver  # noqa: F401
        import uvicorn  # noqa: F401

        return
    pytest.importorskip("mcp.server.mcpserver")
    pytest.importorskip("uvicorn")


@pytest.fixture
def sdk() -> None:
    _require_sdk()


def test_the_sdk_check_wants_version_2_of_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    # Where version 1 of the SDK is installed, "mcp" and "uvicorn" import, but "mcp.server.mcpserver", which the example
    # imports, does not. Empty modules stand in for the two, and None in sys.modules makes the third fail to import.
    monkeypatch.setitem(sys.modules, "mcp", ModuleType("mcp"))
    monkeypatch.setitem(sys.modules, "uvicorn", ModuleType("uvicorn"))
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)
    monkeypatch.delenv("CMD2_MCP_TESTS_NEED_SDK", raising=False)
    with pytest.raises(pytest.skip.Exception):
        _require_sdk()
    monkeypatch.setenv("CMD2_MCP_TESTS_NEED_SDK", "1")
    with pytest.raises(ImportError):
        _require_sdk()


CLIENT = """
import asyncio, json, sys
from mcp import Client


async def main(url, tool, arguments):
    async with Client(url) as client:
        if not tool:
            return [
                {
                    "name": found.name,
                    "read_only": found.annotations.read_only_hint,
                    "open_world": found.annotations.open_world_hint,
                    "has_output_schema": bool(found.output_schema),
                }
                for found in (await client.list_tools()).tools
            ]
        result = await client.call_tool(tool, arguments)
        return {
            "is_error": result.is_error,
            "structured": result.structured_content,
            "text": [getattr(part, "text", None) for part in result.content],
        }


print(json.dumps(asyncio.run(main(sys.argv[1], sys.argv[2], json.loads(sys.argv[3])))))
"""


def ask(url: str, tool: str = "", arguments: dict[str, Any] | None = None) -> Any:
    """List the tools, or call one, from a process of its own, and return what it printed.

    A process, so that the client's own logging (its HTTP library logs each request at INFO) is not in
    the application's process, where the tests measure what the server logs; and so that the deadline
    is real, and it can be called from inside prompt-toolkit's running event loop.
    """
    done = subprocess.run(
        [sys.executable, "-c", CLIENT, url, tool, json.dumps(arguments or {})],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


def environment_without_coverage() -> dict[str, str]:
    """This process's environment, less the variables which start coverage in a Python subprocess.

    With coverage on, pyproject.toml has it start in every Python subprocess, and on Python 3.11, which has no
    sys.monitoring, it warns on the subprocess's stderr. The subprocesses which run the example check its own stderr.
    They need no coverage: it measures only cmd2, which the rest of the suite measures.
    """
    starts_coverage = {"COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START"}
    return {name: value for name, value in os.environ.items() if name not in starts_coverage}


def run_without_sdk(body: str) -> subprocess.CompletedProcess[str]:
    """Run code in a fresh interpreter in which the SDK cannot be imported, installed or not, and without coverage.

    A fresh one, because hiding ``mcp`` in a process which has already imported it leaves its
    submodules importable. The example is loaded as ``ex`` before the code runs.
    """
    preamble = (
        "import sys\n"
        "sys.modules['mcp'] = None\n"
        "sys.modules['uvicorn'] = None\n"
        "import importlib.util, json, logging\n"
        "import cmd2\n"
        "from cmd2 import _mcp_server as server_api, _mcp_snapshot as snapshot_api\n"
        f"spec = importlib.util.spec_from_file_location('ex', {str(EXAMPLE)!r})\n"
        "ex = importlib.util.module_from_spec(spec)\n"
        "sys.modules['ex'] = ex\n"
        "spec.loader.exec_module(ex)\n"
    )
    return subprocess.run(
        [sys.executable, "-c", preamble + body],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=environment_without_coverage(),
    )


def run_with_the_example(body: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run code in a fresh interpreter, with the example loaded as ``ex`` before the code runs, and args in sys.argv[1:].

    Without coverage, as run_without_sdk() runs it.

    For a test which delivers a real SIGINT: in a process of its own, pytest's handling of Ctrl-C is never involved, and
    a handler left behind cannot reach another test.
    """
    preamble = (
        "import importlib.util, json, logging, signal, sys, threading\n"
        "import cmd2\n"
        "from cmd2 import _mcp_server as server_api, _mcp_snapshot as snapshot_api\n"
        f"spec = importlib.util.spec_from_file_location('ex', {str(EXAMPLE)!r})\n"
        "ex = importlib.util.module_from_spec(spec)\n"
        "sys.modules['ex'] = ex\n"
        "spec.loader.exec_module(ex)\n"
    )
    return subprocess.run(
        [sys.executable, "-c", preamble + body, *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=environment_without_coverage(),
    )


def can_bind(port: int) -> bool:
    """Whether the port can be bound again at once, the way the example binds it."""
    try:
        socket.create_server(("127.0.0.1", port)).close()
    except OSError:
        return False
    return True


def free_port() -> int:
    """A port which nothing was listening on a moment ago."""
    with socket.create_server(("127.0.0.1", 0)) as sock:
        return sock.getsockname()[1]


def commands_in(text: str) -> set[str]:
    """The names of the commands in what help with no command answers."""
    commands = re.split(r"\n\n(?:Help topics which are not commands|Shortcuts|Aliases|Macros|Typing a command line):", text)[0]
    return {line.split()[0] for line in commands.splitlines() if line.startswith("  ")}


def names_listed(answer: dict[str, Any]) -> set[str]:
    """The names of the commands in a client's answer from help with no command."""
    return commands_in(answer["text"][0])


@pytest.fixture
def serving(sdk: None) -> Iterator[Any]:
    """A RebuildApp serving on a port the system chose; stopped afterwards."""
    app = RebuildApp(mcp_port=0)
    app.mcp_start()
    assert app.mcp_url is not None, app.mcp_status()
    yield app
    app.mcp_stop()


class ProbeApp(LoopApp):
    """Asks its own server for the list of commands, from a client in another process, when told to."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.probes: list[tuple[Any, str | None, Any]] = []  # the run, the URL, and the answer

    def do_probe(self, _: cmd2.Statement) -> None:
        url = self.mcp_url
        self.probes.append((self._mcp._mcp_run, url, ask(url, "help") if url else None))


def test_serves_one_read_only_tool(serving) -> None:
    [tool] = ask(serving.mcp_url)
    assert tool["name"] == "help"
    # No output schema: the answer is text alone, and is not sent a second time as structured content.
    assert (tool["read_only"], tool["open_world"], tool["has_output_schema"]) == (True, False, False)


def test_the_tool_answers_from_the_snapshot_in_plain_text(serving) -> None:
    snapshot = serving._mcp.mcp_snapshot
    for arguments, command in (({}, ""), ({"command": ""}, ""), ({"command": "help"}, "help")):
        answer = ask(serving.mcp_url, "help", arguments)
        assert (answer["is_error"], answer["structured"]) == (False, None)
        assert answer["text"] == [snapshot_api.answer_help(snapshot, command)]


def test_help_gives_a_nonfinite_default_over_mcp(sdk) -> None:
    class LimitApp(RebuildApp):
        limit_parser = cmd2.Cmd2ArgumentParser()
        limit_parser.add_argument("--limit", type=float, default=float("inf"))

        @cmd2.with_argparser(limit_parser)
        def do_budget(self, args: argparse.Namespace) -> None:
            """Show the limit."""

    app = LimitApp(mcp_port=0)
    try:
        app.mcp_start()
        result = ask(app.mcp_url, "help", {"command": "budget"})
        assert result["is_error"] is False
        assert result["text"][0].endswith("\n  --limit: type float; parser default inf")
    finally:
        app.mcp_stop()


def test_surrogate_escaped_paths_serialize_over_mcp(sdk) -> None:
    path = b"caf\xc3\xa9-\xff".decode("utf-8", errors="surrogateescape")
    expected = "café-" + r"\udcff"

    class PathApp(RebuildApp):
        path_parser = cmd2.Cmd2ArgumentParser()
        path_parser.add_argument("--file", default=path)

        @cmd2.with_argparser(path_parser)
        def do_read(self, _: argparse.Namespace) -> None:
            pass

    app = PathApp(mcp_port=0)
    app.aliases["readfile"] = f"read --file {path}"
    try:
        app.mcp_start()
        described = ask(app.mcp_url, "help", {"command": "read"})
        assert described["is_error"] is False
        # The default is written as JSON, which doubles the backslash that stands for the byte.
        assert described["text"][0].endswith(f"\n  --file: parser default {json.dumps(expected, ensure_ascii=False)}")
        listed = ask(app.mcp_url, "help")["text"][0]
        assert f"\n  readfile = read --file {expected}\n" in listed
    finally:
        app.mcp_stop()


def test_the_tool_says_when_there_is_no_description(serving) -> None:
    serving._mcp.mcp_snapshot = snapshot_api.failed_snapshot(
        serving._mcp.mcp_snapshot.generation + 1, "RuntimeError: a defect"
    )
    for arguments in ({}, {"command": "help"}):
        answer = ask(serving.mcp_url, "help", arguments)
        assert answer["is_error"] is True
        [text] = answer["text"]
        assert text.endswith("No command can be described: RuntimeError: a defect")


def test_help_for_an_unknown_command_is_a_tool_error_which_names_what_exists(serving) -> None:
    result = ask(serving.mcp_url, "help", {"command": "nonesuch"})
    assert result["is_error"] is True
    assert 'There is no command "nonesuch". The commands are: ' in result["text"][0]
    assert "help" in result["text"][0]


def test_stale_snapshot_warns_clients_about_changes_until_recovery(serving, monkeypatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(serving._mcp, "_mcp_build", mock.Mock(side_effect=[RuntimeError("first"), RuntimeError("second")]))
        serving.onecmd_plus_hooks("load")
        assert ask(serving.mcp_url, "help")["text"][0].startswith("The description is out of date: RuntimeError: first\n\n")
        serving.onecmd_plus_hooks("")
        missing = ask(serving.mcp_url, "help", {"command": "extra"})
        assert missing["is_error"]
        assert missing["text"][0].endswith(" The description is out of date: RuntimeError: second")
    serving.onecmd_plus_hooks("")
    current = ask(serving.mcp_url, "help", {"command": "extra"})
    assert current["is_error"] is False
    assert "out of date" not in current["text"][0]


def test_the_next_call_shows_a_command_set_which_a_command_registered(serving) -> None:
    before = ask(serving.mcp_url, "help")
    serving.onecmd_plus_hooks("load")
    after = ask(serving.mcp_url, "help")
    assert "extra" not in names_listed(before)
    assert "extra" in names_listed(after)
    assert ask(serving.mcp_url, "help", {"command": "extra"})["is_error"] is False


def test_a_request_from_another_origin_is_refused(serving) -> None:
    request = urllib.request.Request(
        serving.mcp_url,
        data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Origin": "https://example.com",
        },
    )
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=10)
    assert 400 <= refused.value.code < 500


def test_stopping_ends_the_worker_frees_the_port_and_writes_nothing(sdk, capfd) -> None:
    before = logging_state()
    app = RebuildApp(mcp_port=0)
    app.mcp_start()
    run = app._mcp._mcp_run
    ask(app.mcp_url, "list_commands")
    app.mcp_stop()
    assert not run.worker.is_alive()
    assert (run.outcome, run.stop_requested, run.abandoned) == ("stopped", True, False)
    assert can_bind(run.port)
    assert app.mcp_url is None
    assert logging_state() == before
    assert capfd.readouterr() == ("", "")
    app.mcp_stop()  # again: nothing


def test_cmdloop_run_twice_serves_both_times(sdk) -> None:
    port = free_port()
    app = ProbeApp(mcp_port=port, stdin=io.StringIO("probe\nquit\nprobe\nquit\n"))
    app.cmdloop()
    app.cmdloop()
    (first_run, _, first), (second_run, _, second) = app.probes
    assert first is not None
    assert second is not None
    assert first_run is not second_run
    assert first_run.number != second_run.number
    assert first_run.port == second_run.port == port
    assert can_bind(port)


def test_an_inner_cmdloop_starts_no_second_server_and_leaves_the_first_serving(sdk) -> None:
    app = ProbeApp(mcp_port=0, stdin=io.StringIO("inner\nprobe\nquit\nprobe\nquit\n"))
    app.cmdloop()
    assert app.starts == 1
    (inside_run, inside_url, inside), (after_run, after_url, after) = app.probes
    assert inside is not None
    assert after is not None
    assert inside_run is after_run is app._mcp._mcp_run
    assert inside_url == after_url == app._mcp._mcp_run.url


def test_a_second_application_on_the_same_port_warns_and_runs_without_a_server(serving, capsys) -> None:
    port = serving._mcp._mcp_run.port
    capsys.readouterr()
    second = RebuildApp(mcp_port=port)
    second.mcp_start()
    assert second.mcp_url is None
    err = capsys.readouterr().err
    assert err.count("MCP server not started") == 1
    assert str(port) in err
    assert ask(serving.mcp_url, "help")["is_error"] is False
    status = second.mcp_status()
    assert status[0] == f"No MCP server: {second._mcp._mcp_run.problem}"
    assert f"port {port}: OSError" in status[0]


def test_a_replacement_binds_at_once_while_a_client_is_still_connected(sdk) -> None:
    first = RebuildApp(mcp_port=0)
    first.mcp_start()
    assert first.mcp_url is not None, first.mcp_status()
    port = first._mcp._mcp_run.port
    with socket.create_connection(("127.0.0.1", port), timeout=10):
        first.mcp_stop()
        second = RebuildApp(mcp_port=port)
        second.mcp_start()
        try:
            assert second.mcp_url == f"http://127.0.0.1:{port}/mcp", second.mcp_status()
            assert ask(second.mcp_url, "help")["is_error"] is False
        finally:
            second.mcp_stop()


@pytest.mark.parametrize("port", [70000, -1])
def test_a_port_which_is_not_a_port_is_a_warning(port: int, sdk, capsys) -> None:  # Review Focus 2
    before = logging_state()
    handler = signal.getsignal(signal.SIGINT)
    app = RebuildApp(mcp_port=port)
    app.mcp_start()
    assert app.mcp_url is None
    err = capsys.readouterr().err
    assert err.count("MCP server not started") == 1
    assert f"port {port}:" in err
    assert logging_state() == before
    assert signal.getsignal(signal.SIGINT) is handler  # the bind raised while Ctrl-C was held off: put back all the same


def test_without_the_sdk_the_application_warns_and_carries_on(monkeypatch, capsys) -> None:
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)
    before = logging_state()
    app = RebuildApp(mcp_port=0)
    app.mcp_start()
    assert app.mcp_url is None
    assert app._mcp.mcp_snapshot.commands
    err = capsys.readouterr().err
    assert err.count("MCP server not started") == 1
    assert "pip install 'cmd2[mcp]'" in err
    assert app.mcp_status()[0].startswith("No MCP server")
    assert logging_state() == before


@pytest.mark.parametrize("step", ["_mcp_asgi_app()", "uvicorn.Server", "threading.Thread.start"])
def test_a_start_which_fails_part_of_the_way_is_undone(step: str, sdk, capsys, monkeypatch) -> None:
    import uvicorn

    part_way = RuntimeError("part way")
    before = logging_state()
    handler = signal.getsignal(signal.SIGINT)
    app = RebuildApp(mcp_port=0)
    if step == "_mcp_asgi_app()":
        monkeypatch.setattr(app._mcp, "_mcp_asgi_app", mock.Mock(side_effect=part_way))
    elif step == "uvicorn.Server":
        monkeypatch.setattr(uvicorn, "Server", mock.Mock(side_effect=part_way))
    else:
        start = threading.Thread.start

        def start_any_but_a_worker(thread: threading.Thread) -> None:
            if thread.name.startswith("mcp-server-"):
                raise part_way
            start(thread)

        monkeypatch.setattr(threading.Thread, "start", start_any_but_a_worker)
    app.mcp_start()
    run = app._mcp._mcp_run
    assert run.port != 0  # the socket was bound before the step failed
    assert can_bind(run.port)
    assert server_api._shared_logging.holds == 0
    assert logging_state() == before
    err = capsys.readouterr().err
    assert err.count("MCP server not started") == 1
    assert "part way" in err
    assert app.mcp_url is None
    status = app.mcp_status()
    assert status[0].startswith("No MCP server")
    assert "part way" in status[0]
    assert run.worker is None
    assert signal.getsignal(signal.SIGINT) is handler  # Thread.start() raised while Ctrl-C was held off: put back all the same


def test_ctrl_c_part_of_the_way_through_a_start_is_undone_by_the_loop(sdk, monkeypatch) -> None:
    before = logging_state()
    app = RebuildApp(mcp_port=0)
    monkeypatch.setattr(app._mcp, "_mcp_asgi_app", mock.Mock(side_effect=KeyboardInterrupt))
    releases = mock.Mock(wraps=server_api._shared_logging.release)
    monkeypatch.setattr(server_api._shared_logging, "release", releases)
    with mock.patch.object(app._mcp, "mcp_stop", wraps=app._mcp.mcp_stop) as stop, pytest.raises(KeyboardInterrupt):
        app.cmdloop()
    assert stop.call_count == 2  # the start undid what it got done, and then the loop's stop found nothing left to do
    releases.assert_called_once()  # so the hold on the logging was let go of once
    assert app._mcp._mcp_run.port != 0  # the socket was bound before the interrupt
    assert can_bind(app._mcp._mcp_run.port)
    assert server_api._shared_logging.holds == 0
    assert logging_state() == before


@needs_a_pipe_prompt
def test_nothing_is_published_at_a_continuation_prompt_as_a_client_sees_it(sdk) -> None:
    class AsksAtPrompts(LoopApp):
        """Asks its own server for the list of commands at each prompt, as a client in another process."""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.asked: list[tuple[int, dict[str, Any]]] = []  # for each entry of at_prompts: the generation, the answer

        def pre_prompt(self) -> None:
            super().pre_prompt()
            snapshot = self._mcp.mcp_snapshot
            answer = ask(self.mcp_url, "help")
            assert answer["text"] == [snapshot_api.answer_help(snapshot)]  # the client is served the one published
            self.asked.append((snapshot.generation, answer))

    app = AsksAtPrompts(mcp_port=0)
    with piped(app) as pipe_input:
        type_lines(pipe_input, "outer", "two;", "quit")
        app.cmdloop()
    began, before = app.seen["outer began"]
    ended = app.seen["outer ended"]
    assert ended == began + 1  # one prompt while outer ran: the continuation prompt of "multi one"
    (generation_at_continuation, at_continuation), (generation_after_outer, after_outer) = app.asked[began], app.asked[ended]
    assert generation_at_continuation == before
    assert "gated" not in names_listed(at_continuation)
    assert generation_after_outer > before
    assert "gated" not in names_listed(after_outer)


def test_status_lines(serving, monkeypatch) -> None:
    snapshot = serving._mcp.mcp_snapshot
    categories = {command.category for command in snapshot.commands}
    status = serving.mcp_status()
    assert status[0] == f"Serving http://127.0.0.1:{serving._mcp._mcp_run.port}/mcp"
    [description] = [line for line in status if line.startswith(f"Description {snapshot.generation}, built ")]
    assert re.fullmatch(rf"Description {snapshot.generation}, built \d\d:\d\d:\d\d: .*", description)
    assert description.endswith(f": {len(snapshot.commands)} commands in {len(categories)} categories")
    build = serving._mcp._mcp_build
    monkeypatch.setattr(serving._mcp, "_mcp_build", mock.Mock(side_effect=RuntimeError("a defect")))
    serving.onecmd_plus_hooks("help")
    failed = serving.mcp_status()
    assert failed[0] == status[0]
    [stale] = [line for line in failed if line.startswith("The description is out of date")]
    assert "a defect" in stale
    assert description in failed  # the generation shown is unchanged
    monkeypatch.setattr(serving._mcp, "_mcp_build", build)
    serving.onecmd_plus_hooks("help")
    assert not any(line.startswith("The description is out of date") for line in serving.mcp_status())
    serving.mcp_stop()
    assert serving.mcp_status()[0] == "No MCP server: it was stopped"


def test_a_start_while_serving_makes_no_new_run_binds_nothing_and_warns_of_nothing(serving, capfd, monkeypatch) -> None:
    run = serving._mcp._mcp_run
    capfd.readouterr()
    binds = mock.Mock(wraps=socket.create_server)
    monkeypatch.setattr(socket, "create_server", binds)
    serving.mcp_start()
    assert serving._mcp._mcp_run is run
    assert serving.mcp_url == run.url
    binds.assert_not_called()
    assert server_api._shared_logging.holds == 1
    assert capfd.readouterr() == ("", "")


def test_ctrl_c_part_of_the_way_through_a_direct_start_is_undone_by_the_start(sdk) -> None:
    before = logging_state()
    app = RebuildApp(mcp_port=0)
    try:
        with (
            mock.patch.object(app._mcp, "mcp_stop", wraps=app._mcp.mcp_stop) as stop,
            mock.patch.object(app._mcp, "_mcp_asgi_app", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            app.mcp_start()  # called directly, so no cmdloop() is there to undo what it got done
        interrupted = app._mcp._mcp_run
        stop.assert_called_once()
        assert interrupted.port != 0  # it had bound its socket and taken a hold on the logging
        assert interrupted.stop_requested
        assert can_bind(interrupted.port)
        assert server_api._shared_logging.holds == 0
        assert logging_state() == before
        assert app.mcp_status()[0] == "No MCP server: it was stopped"
        app.mcp_start()
        assert app.mcp_url is not None, app.mcp_status()
        assert app._mcp._mcp_run is not interrupted
        assert server_api._shared_logging.holds == 1  # the new run's alone
    finally:
        app.mcp_stop()  # whichever run is the last, even when an assertion above failed
    assert logging_state() == before


def hold_the_worker_as_it_lets_go_of_the_logging(run: Any, entered: threading.Event, release: threading.Event) -> None:
    """Make the run's worker wait as it enters release_logging(): it has recorded how it ended, and still holds the logging.

    It waits until release is set, or 30 seconds. The test sets it in a finally.
    """
    let_go = run.release_logging

    def held() -> None:
        if threading.current_thread() is run.worker:
            entered.set()
            release.wait(30)
        let_go()

    run.release_logging = held


def test_status_says_a_run_ended_by_itself_once_its_worker_has_recorded_how(sdk) -> None:
    entered, release = threading.Event(), threading.Event()
    app = RebuildApp(mcp_port=0)
    app.mcp_start()
    run = app._mcp._mcp_run
    try:
        hold_the_worker_as_it_lets_go_of_the_logging(run, entered, release)
        assert app.mcp_status()[0] == f"Serving {run.url}"
        run.server.should_exit = True  # as if the server had ended for a reason of its own
        assert entered.wait(30)
        assert run.worker.is_alive()  # it has not let go of the logging yet,
        assert run.server.started  # and uvicorn still says it started,
        assert (run.stop_requested, run.outcome) == (False, "stopped")  # but it has recorded how it ended
        assert app.mcp_url is None
        assert app.mcp_status()[0] == "No MCP server: it ended by itself (stopped)"
    finally:
        release.set()
        app.mcp_stop()
        if run.worker is not None:
            run.worker.join(timeout=30)
    assert not run.worker.is_alive()


def test_status_prefers_a_problem_then_a_failure_then_a_stop_then_how_the_worker_ended() -> None:
    assert RebuildApp(mcp_port=None).mcp_status()[0] == "No MCP server: no port was configured"
    app = RebuildApp(mcp_port=0)
    assert app.mcp_status()[0] == "No MCP server: it has not been started"
    # Set the fields as the worker would set them when it exits.
    run = app._mcp._mcp_run = server_api._Run(0)
    assert app.mcp_status()[0] == "No MCP server: it has not been started"  # nothing recorded: not "ended by itself"
    run.outcome = "stopped"
    assert app.mcp_status()[0] == "No MCP server: it ended by itself (stopped)"
    run.stop_requested = True
    assert app.mcp_status()[0] == "No MCP server: it was stopped"
    run.outcome, run.detail = "failed", "RuntimeError: a defect"
    assert app.mcp_status()[0] == "No MCP server: it failed (RuntimeError: a defect)"
    run.problem = "MCP server not started on port 0: the reason. Continuing without it."
    assert app.mcp_status()[0] == f"No MCP server: {run.problem}"


def test_a_stop_which_ctrl_c_cut_short_is_finished_by_the_next_stop() -> None:
    app = RebuildApp(mcp_port=0)
    run = app._mcp._mcp_run = server_api._Run(0)  # a run whose fields are set here as a start would set them
    told = threading.Event()

    class Server:
        """Stands in for uvicorn's: Ctrl-C arrives just as the first stop tells it to exit."""

        started = True
        interrupted = False

        @property
        def should_exit(self) -> bool:
            return told.is_set()

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            if not self.interrupted:
                self.interrupted = True
                raise KeyboardInterrupt
            told.set()

        def run(self, sockets: list[socket.socket]) -> None:
            told.wait(30)  # serves until it is told to exit

    run.server = Server()
    run.sock = socket.socket()
    run.take_logging()
    # The real worker's target, which records how it ended and lets go of the logging as its last act.
    run.worker = threading.Thread(target=server_api.McpServer._mcp_serve, args=(run,), name="mcp-server-test", daemon=True)
    run.worker.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            app.mcp_stop()
        app.mcp_stop()  # not "stopped already": the first stop did not get as far as telling the server
        assert told.is_set()
        run.worker.join(30)
        assert not run.worker.is_alive()
        assert run.sock.fileno() == -1
        assert (run.abandoned, run.outcome, run._holds_logging) == (False, "stopped", False)
        assert app.mcp_url is None
    finally:
        told.set()
        run.sock.close()
        run.release_logging()


def test_a_wait_which_ctrl_c_cut_short_leaves_the_logging_to_a_worker_which_runs_on() -> None:
    app = RebuildApp(mcp_port=0)
    run = app._mcp._mcp_run = server_api._Run(0)  # a run whose fields are set here as a start would set them
    resume = threading.Event()

    class Server:
        """Stands in for uvicorn's: it serves until the test lets it end."""

        started = True
        should_exit = False

        def run(self, sockets: list[socket.socket]) -> None:
            resume.wait(30)

    run.server = Server()
    run.sock = socket.socket()
    holds = server_api._shared_logging.holds
    run.take_logging()
    worker = threading.Thread(target=server_api.McpServer._mcp_serve, args=(run,), name="mcp-server-test", daemon=True)
    worker.start()
    run.worker = worker

    def join_as_python_3_11_does(timeout: float | None = None) -> None:
        # On Python 3.11 and 3.12, Ctrl-C during join() raises KeyboardInterrupt and leaves is_alive() false after it,
        # though the thread runs on. Python 3.13 and later do not, so the two are made to behave so here.
        worker.is_alive = lambda: False
        raise KeyboardInterrupt

    worker.join = join_as_python_3_11_does
    try:
        with pytest.raises(KeyboardInterrupt):
            app.mcp_stop()
        assert run.abandoned is True  # given up on: it had recorded no outcome
        assert run._holds_logging is True  # still the worker's to let go of, as its last act
        assert server_api._shared_logging.holds == holds + 1
        assert app.mcp_status()[1] == f"The worker of run {run.number} was cancelled, and has not ended yet"
    finally:
        resume.set()
        threading.Thread.join(worker, 30)
        run.sock.close()
    assert run.outcome == "cancelled"
    assert (run._holds_logging, server_api._shared_logging.holds) == (False, holds)


def test_a_release_of_the_logging_which_ctrl_c_interrupts_is_finished_all_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    app = RebuildApp(mcp_port=0)
    # Startup failed before a worker started, so the main thread must release the logging.
    run = app._mcp._mcp_run = server_api._Run(0)
    holds = server_api._shared_logging.holds
    run.take_logging()
    release = server_api._shared_logging.release
    interrupted: list[bool] = []

    def interrupt_then_release() -> None:
        if not interrupted:
            interrupted.append(True)
            signal.raise_signal(signal.SIGINT)  # Ctrl-C, just as the run lets go of its hold
        release()

    monkeypatch.setattr(server_api._shared_logging, "release", interrupt_then_release)
    handler = signal.signal(signal.SIGINT, signal.default_int_handler)  # Python's own, whatever the test runner installed
    try:
        with pytest.raises(KeyboardInterrupt):
            app.mcp_stop()
        app.mcp_stop()  # the stop was cut short, so this one finishes it
        left = (run._holds_logging, server_api._shared_logging.holds)  # read before the clean-up below can change it
    finally:
        signal.signal(signal.SIGINT, handler)
        while server_api._shared_logging.holds > holds:
            release()  # so that no later test finds the logging changed
    assert interrupted == [True]
    assert left == (False, holds)
    assert run.stop_finished is True


def test_status_shows_a_library_record_whose_arguments_do_not_fit_its_format() -> None:
    app = RebuildApp()
    malformed = logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 0, "%s and %s", ("only one",), None)
    handler = server_api._shared_logging._handler
    try:
        server_api._shared_logging.take()
        try:
            logging.getLogger("uvicorn.error").handle(malformed)
        finally:
            server_api._shared_logging.release()
        status = app.mcp_status()
    finally:
        # The kept records are the whole process's: take this one out again, so that no later test meets it.
        with handler.lock, contextlib.suppress(ValueError):
            handler.kept.remove(malformed)
    assert status[-1].endswith(f" {threading.current_thread().name} ERROR: %s and %s")


# ---------------------------------------------------------------------------------------------------------------------
# The server when it cannot start, a worker which was given up on, and two runs alive at once. These need the SDK too.
# ---------------------------------------------------------------------------------------------------------------------


def _with_server(server_class: type[server_api.McpServer]) -> RebuildApp:
    """Use a transport with controlled startup or shutdown in an otherwise ordinary cmd2 application."""
    app = RebuildApp(mcp_port=0)
    app._mcp = server_class(app=app, port=0, name="test server", leave_out=())
    return app


class FailsAtOnce(server_api.McpServer):
    """Its server fails its startup, so uvicorn ends with SystemExit and never takes the socket."""

    def _mcp_asgi_app(self) -> Any:
        from starlette.applications import Starlette

        @contextlib.asynccontextmanager
        async def lifespan(_: Starlette) -> AsyncIterator[None]:
            raise RuntimeError("the startup failed")
            yield

        return Starlette(lifespan=lifespan)


class StartsTooSlowly(server_api.McpServer):
    """Its server's startup is held until the test lets it go, past both of the main thread's waits."""

    MCP_START_TIMEOUT = 0.3
    MCP_STOP_TIMEOUT = 0.3

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.hold = threading.Event()

    def _mcp_asgi_app(self) -> Any:
        app = super()._mcp_asgi_app()
        inner = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(starlette: Any) -> AsyncIterator[None]:
            await asyncio.to_thread(self.hold.wait)  # in a thread of its own, so the worker's event loop is not blocked
            async with inner(starlette):
                yield

        app.router.lifespan_context = lifespan
        return app


@pytest.fixture
def no_thread_exceptions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail the test if an exception reached threading.excepthook, which would print a traceback, while it ran."""
    seen: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", seen.append)
    yield
    assert not seen, [
        f"{args.thread.name if args.thread else None}: {args.exc_type.__name__}: {args.exc_value}" for args in seen
    ]


# A test which compares logging_state() before a start with after it starts its own StartsTooSlowly in its body, and lets the
# worker go in a finally of its own. At the start of each phase of a test, pytest (9.2 here) attaches its capture handlers to
# every logger whose propagate is off, so a hold taken while this fixture is set up shows in the test's body as two handlers
# more on each library logger.
@pytest.fixture
def given_up_on(sdk: None) -> Iterator[Any]:
    """A StartsTooSlowly whose start was given up on, with its worker still held."""
    app = _with_server(StartsTooSlowly)
    app.mcp_start()
    worker = app._mcp._mcp_run.worker
    try:
        yield app
    finally:
        app._mcp.hold.set()
        worker.join(timeout=30)
        assert not worker.is_alive()


class RecordingHandler(logging.Handler):
    """Keeps every record it is given, and writes nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextlib.contextmanager
def recorded_at_the_root(level: int) -> Iterator[list[logging.LogRecord]]:
    """Every record which reaches the root logger's handlers, with the root logger at the level given. Both put back."""
    root = logging.getLogger()
    saved_level = root.level
    recording = RecordingHandler()
    root.addHandler(recording)
    root.setLevel(level)
    try:
        yield recording.records
    finally:
        root.setLevel(saved_level)
        root.removeHandler(recording)


def from_the_libraries(records: list[logging.LogRecord]) -> list[str]:
    """The names of the loggers which logged those of the records that came from a library the server uses."""
    return [record.name for record in records if record.name.partition(".")[0] in server_api.LIBRARY_LOGGERS]


def propagating() -> list[str]:
    """The library loggers whose propagate is on."""
    return [name for name in server_api.LIBRARY_LOGGERS if logging.getLogger(name).propagate]


def test_a_server_which_fails_at_once(sdk, capfd, no_thread_exceptions) -> None:
    before = logging_state()
    app = _with_server(FailsAtOnce)
    app.mcp_start()
    run = app._mcp._mcp_run
    assert run.port != 0  # the socket was bound, so can_bind() below is not vacuous
    assert not run.worker.is_alive()
    assert (run.outcome, run.abandoned) == ("failed", False)
    assert run.detail.startswith("SystemExit")
    assert can_bind(run.port)
    status = app.mcp_status()
    assert status[0] == f"No MCP server: {run.problem}"
    assert f"the server ended before it began serving: {run.detail}" in status[0]
    assert logging_state() == before
    assert capfd.readouterr() == ("", f"{run.problem}\n")  # one warning, and nothing else


def test_a_server_which_starts_too_slowly_is_given_up_on(sdk, capfd, no_thread_exceptions) -> None:
    before = logging_state()
    app = _with_server(StartsTooSlowly)
    app.mcp_start()
    run = app._mcp._mcp_run
    try:
        assert run.worker.is_alive()
        assert (run.stop_requested, run.abandoned, run.outcome) == (True, True, None)
        assert run.port != 0
        assert can_bind(run.port)  # at once: the socket was closed, though the worker is alive
        assert app.mcp_url is None
        assert f"did not begin serving within {StartsTooSlowly.MCP_START_TIMEOUT} seconds" in run.problem
        status = app.mcp_status()
        assert status[0] == f"No MCP server: {run.problem}"
        assert f"The worker of run {run.number} was cancelled, and has not ended yet" in status
        assert logging_state() != before  # not yet: a worker can still log, so it still holds the logging
        assert propagating() == []
        assert capfd.readouterr() == ("", f"{run.problem}\n")
    finally:
        app._mcp.hold.set()
        run.worker.join(timeout=30)
        assert not run.worker.is_alive()


def test_the_worker_which_was_given_up_on_ends_quietly_when_released(sdk, capfd, no_thread_exceptions) -> None:
    before = logging_state()
    app = _with_server(StartsTooSlowly)
    app.mcp_start()
    run = app._mcp._mcp_run
    try:
        capfd.readouterr()  # the warning, which the test above looks at
        app._mcp.hold.set()
        run.worker.join(timeout=30)
        assert not run.worker.is_alive()
        assert run.outcome == "cancelled"
        assert run.detail.startswith("OSError")  # it found its socket closed
        assert capfd.readouterr() == ("", "")
        assert can_bind(run.port)
        status = app.mcp_status()
        assert status[0] == f"No MCP server: {run.problem}"
        assert f"The worker of run {run.number} was cancelled, and has ended (cancelled: {run.detail})" in status
        assert logging_state() == before
    finally:
        app._mcp.hold.set()
        run.worker.join(timeout=30)
        assert not run.worker.is_alive()


def test_two_runs_alive_at_once_first_ends_first(sdk, no_thread_exceptions) -> None:
    with recorded_at_the_root(logging.DEBUG) as root_saw:
        before = logging_state()
        first = _with_server(StartsTooSlowly)
        first.mcp_start()
        held = first._mcp._mcp_run.worker
        try:
            assert held.is_alive()
            assert propagating() == []  # the held worker still holds the logging
            second = RebuildApp(mcp_port=0)
            second.mcp_start()
            try:
                assert ask(second.mcp_url, "help")["is_error"] is False
                first._mcp.hold.set()
                held.join(timeout=30)
                assert not held.is_alive()
                assert first._mcp._mcp_run.outcome == "cancelled"
                assert propagating() == []  # the second still holds it
                assert ask(second.mcp_url, "help")["is_error"] is False
            finally:
                second.mcp_stop()
        finally:
            first._mcp.hold.set()
            held.join(timeout=30)
            assert not held.is_alive()
        assert from_the_libraries(root_saw) == []
        assert logging_state() == before


def test_two_runs_alive_at_once_second_ends_first(sdk, no_thread_exceptions) -> None:
    with recorded_at_the_root(logging.DEBUG) as root_saw:
        before = logging_state()
        first = _with_server(StartsTooSlowly)
        first.mcp_start()
        held = first._mcp._mcp_run.worker
        try:
            second = RebuildApp(mcp_port=0)
            second.mcp_start()
            try:
                assert ask(second.mcp_url, "help")["is_error"] is False
            finally:
                second.mcp_stop()
            assert second._mcp._mcp_run.outcome == "stopped"
            assert held.is_alive()
            assert propagating() == []  # the first worker can still log, so it still holds the logging
            first._mcp.hold.set()
            held.join(timeout=30)
            assert first._mcp._mcp_run.outcome == "cancelled"
        finally:
            first._mcp.hold.set()
            held.join(timeout=30)
            assert not held.is_alive()
        assert from_the_libraries(root_saw) == []
        assert logging_state() == before


def test_status_of_one_run_is_not_changed_by_another_runs_error(no_thread_exceptions, given_up_on) -> None:
    first = given_up_on._mcp._mcp_run
    second = RebuildApp(mcp_port=0)
    second.mcp_start()
    try:
        assert ask(second.mcp_url, "help")["is_error"] is False
        given_up_on._mcp.hold.set()
        first.worker.join(timeout=30)
        assert first.outcome == "cancelled"
        status = second.mcp_status()
        assert status[0] == f"Serving {second._mcp._mcp_run.url}"
        heading = status.index("Recent log records from every MCP server this process has run:")
        from_first = [index for index, line in enumerate(status) if f" mcp-server-{first.number} ERROR: " in line]
        assert from_first  # the error which the released worker logged: nothing has been logged since
        assert min(from_first) > heading
        assert (second._mcp._mcp_run.problem, second._mcp._mcp_run.detail, second._mcp._mcp_run.outcome) == (None, None, None)
        assert ask(second.mcp_url, "help")["is_error"] is False
    finally:
        second.mcp_stop()


def test_no_other_library_logs_at_info_or_above(sdk, no_thread_exceptions) -> None:
    with recorded_at_the_root(logging.INFO) as root_saw:
        app = RebuildApp(mcp_port=0)
        app.mcp_start()
        try:
            assert ask(app.mcp_url, "help")["is_error"] is False
            assert ask(app.mcp_url, "help", {"command": "nonesuch"})["is_error"] is True
        finally:
            app.mcp_stop()
        _with_server(FailsAtOnce).mcp_start()
        slow = _with_server(StartsTooSlowly)
        slow.mcp_start()
        held = slow._mcp._mcp_run.worker
        try:
            assert held.is_alive()
        finally:
            slow._mcp.hold.set()  # what a worker logs when it resumes after it was given up on is looked at too
            held.join(timeout=30)
            assert not held.is_alive()
    assert [(record.name, record.levelname, record.getMessage()) for record in root_saw] == []


@pytest.mark.parametrize("ending", ["stopped", "failed at once", "started too slowly"])
@pytest.mark.parametrize(
    "state", ["root handler on stderr at INFO", "root with no handler", "handlers the application attached"]
)
def test_logging_is_as_it_was(state: str, ending: str, sdk, capfd, no_thread_exceptions) -> None:
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    attached = {"mcp.server.streamable_http_manager": RecordingHandler(), "uvicorn.access": RecordingHandler()}
    saved_levels = {name: logging.getLogger(name).level for name in attached}
    if state == "root handler on stderr at INFO":
        on_stderr = logging.StreamHandler(sys.stderr)
        on_stderr.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        root.addHandler(on_stderr)
        root.setLevel(logging.INFO)
    elif state == "root with no handler":
        root.handlers = []
    else:
        # As an application which asks for these records does: a handler of its own, and a level which lets them through.
        logging.getLogger("mcp.server.streamable_http_manager").setLevel(logging.DEBUG)
        logging.getLogger("uvicorn.access").setLevel(logging.INFO)
        for name, handler in attached.items():
            logging.getLogger(name).addHandler(handler)
    own_message = ""
    try:
        before = logging_state()
        server_class = {"stopped": server_api.McpServer, "failed at once": FailsAtOnce, "started too slowly": StartsTooSlowly}
        app = _with_server(server_class[ending])
        app.mcp_start()
        run = app._mcp._mcp_run
        try:
            assert (app.mcp_url is not None) == (ending == "stopped"), app.mcp_status()
            if state == "root with no handler":
                assert (root.handlers, root.level) == ([], saved_level)
            if state == "handlers the application attached":
                assert all(handler in logging.getLogger(name).handlers for name, handler in attached.items())
            if ending == "stopped":
                access = attached["uvicorn.access"].records
                received = len(access)
                assert ask(app.mcp_url, "help")["is_error"] is False
                if state == "handlers the application attached":
                    assert len(access) > received  # the lines logged there while a request was served
            if state == "root handler on stderr at INFO":
                logging.getLogger("the.application").info("its own message")
                own_message = "the.application: its own message\n"
        finally:
            app.mcp_stop()
            if isinstance(app._mcp, StartsTooSlowly):
                app._mcp.hold.set()
                run.worker.join(timeout=30)
                assert not run.worker.is_alive()
        if state == "handlers the application attached":
            assert all(handler in logging.getLogger(name).handlers for name, handler in attached.items())
            if ending == "stopped":
                # The SDK logs there as its server starts and stops, and nothing while its own client's requests are served.
                # The application's handler received each of those records, as the server's own handler did.
                manager = attached["mcp.server.streamable_http_manager"].records
                kept = [
                    record
                    for record in server_api._shared_logging.records()
                    if record.name == "mcp.server.streamable_http_manager"
                ]
                assert manager
                assert kept[-len(manager) :] == manager
        assert logging_state() == before
        warning = "" if ending == "stopped" else f"{run.problem}\n"
        assert capfd.readouterr() == ("", warning + own_message)
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)
        for name, handler in attached.items():
            logging.getLogger(name).removeHandler(handler)
            logging.getLogger(name).setLevel(saved_levels[name])


# ---------------------------------------------------------------------------------------------------------------------
# Which comes first: Ctrl-C or what a start takes; a worker's outcome or the end of the main thread's wait for it. Each
# test establishes the order with threading.Event waits, each of them bounded, and lets every gate go in a finally.
# ---------------------------------------------------------------------------------------------------------------------

# The start of a run_with_the_example() program which delivers a real SIGINT. Its application's server startup is held
# until the program sets hold, past both of the main thread's waits, as StartsTooSlowly's is.
HELD_IN_A_SUBPROCESS = """
import asyncio, contextlib, io, socket

hold = threading.Event()


class HeldServer(server_api.McpServer):
    MCP_START_TIMEOUT = 0.3
    MCP_STOP_TIMEOUT = 0.3

    def _mcp_asgi_app(self):
        app = super()._mcp_asgi_app()
        inner = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(starlette):
            await asyncio.to_thread(hold.wait, 30)
            async with inner(starlette):
                yield

        app.router.lifespan_context = lifespan
        return app


def make_app(**kwargs):
    app = cmd2.Cmd(mcp_port=0, allow_cli_args=False, **kwargs)
    app._mcp = HeldServer(app, port=0, name="interrupt test", leave_out=())
    return app


def logging_state():
    loggers = [logging.getLogger(name) for name in ("", "uvicorn", "mcp")]
    return [(list(logger.handlers), logger.level, logger.propagate) for logger in loggers]


def can_bind(port):
    try:
        socket.create_server(("127.0.0.1", port)).close()
    except OSError:
        return False
    return True


before, handler = logging_state(), signal.getsignal(signal.SIGINT)
"""

# Ctrl-C as the worker is launched: the real Thread.start(), then SIGINT on the main thread before start() returns.
# sys.argv[1] names the method which starts: cmdloop or mcp_start.
INTERRUPTED_AT_LAUNCH = """
launched = []
start = threading.Thread.start


def start_then_interrupt(thread):
    start(thread)
    if thread.name.startswith("mcp-server-"):
        launched.append(thread)
        signal.raise_signal(signal.SIGINT)


threading.Thread.start = start_then_interrupt
app = make_app(stdin=io.StringIO("quit\\n"))
try:
    getattr(app, sys.argv[1])()
except KeyboardInterrupt:
    interrupted = True
else:
    interrupted = False
finally:
    threading.Thread.start = start
run = app._mcp._mcp_run
found = {
    "interrupted": interrupted,
    "handler restored": signal.getsignal(signal.SIGINT) is handler,
    "launched": len(launched),
    "the run's worker": run.worker is launched[0] if launched else None,
    "alive": launched[0].is_alive() if launched else None,
    "port bound": run.port != 0,
    "can bind": can_bind(run.port),
    "holds": server_api._shared_logging.holds,
    "propagating": [name for name in server_api.LIBRARY_LOGGERS if logging.getLogger(name).propagate],
    "stop requested, abandoned, outcome": [run.stop_requested, run.abandoned, run.outcome],
}
hold.set()
for thread in launched:
    thread.join(30)
found["ended"] = not any(thread.is_alive() for thread in launched)
found["outcome"] = run.outcome
found["logging as it was"] = logging_state() == before
print(json.dumps(found))
"""

# Ctrl-C just after the start has taken the logging, or bound its socket: sys.argv[1] says which.
INTERRUPTED_AS_IT_TAKES = """
take, create_server = server_api._shared_logging.take, socket.create_server


def take_then_interrupt():
    take()
    signal.raise_signal(signal.SIGINT)


def bind_then_interrupt(*args, **kwargs):
    sock = create_server(*args, **kwargs)
    signal.raise_signal(signal.SIGINT)
    return sock


if sys.argv[1] == "taking the logging":
    server_api._shared_logging.take = take_then_interrupt
else:
    socket.create_server = bind_then_interrupt
app = make_app()
try:
    app.mcp_start()
except KeyboardInterrupt:
    interrupted = True
else:
    interrupted = False
finally:
    server_api._shared_logging.take, socket.create_server = take, create_server
run = app._mcp._mcp_run
found = {
    "interrupted": interrupted,
    "handler restored": signal.getsignal(signal.SIGINT) is handler,
    "holds": server_api._shared_logging.holds,
    "logging as it was": logging_state() == before,
    "socket": None if run.sock is None else run.sock.fileno(),
    "can bind": can_bind(run.port) if run.port != 0 else None,
    "worker": run.worker is not None,
}
hold.set()
if run.worker is not None:
    run.worker.join(30)
print(json.dumps(found))
"""


@pytest.mark.parametrize("starts", ["cmdloop", "mcp_start"])
def test_ctrl_c_at_launch_is_delivered_once_the_run_has_its_worker(starts: str, sdk) -> None:
    done = run_with_the_example(HELD_IN_A_SUBPROCESS + INTERRUPTED_AT_LAUNCH, starts)
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""  # nothing reached threading.excepthook, and the libraries' records reached no handler
    assert json.loads(done.stdout) == {
        "interrupted": True,  # the interrupt reached the caller,
        "handler restored": True,  # and the handler it found is back,
        "launched": 1,
        "the run's worker": True,  # but only once the worker which was launched had been recorded in its run,
        "alive": True,  # which, while that worker is still held,
        "stop requested, abandoned, outcome": [True, True, None],  # has given up on it,
        "port bound": True,
        "can bind": True,  # has let go of the port,
        "holds": 1,  # and has left the hold on the logging to it,
        "propagating": [],
        "ended": True,  # which, once released, ends,
        "outcome": "cancelled",  # records that it was cancelled,
        "logging as it was": True,  # and lets go of the logging.
    }


@pytest.mark.parametrize("moment", ["taking the logging", "binding the socket"])
def test_ctrl_c_as_a_start_takes_what_it_owns_is_delivered_once_the_run_has_recorded_it(moment: str, sdk) -> None:
    done = run_with_the_example(HELD_IN_A_SUBPROCESS + INTERRUPTED_AS_IT_TAKES, moment)
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    bound = moment == "binding the socket"
    assert json.loads(done.stdout) == {
        "interrupted": True,
        "handler restored": True,
        "holds": 0,  # the run knew of its hold on the logging, so the start's cleanup let go of it
        "logging as it was": True,
        "socket": -1 if bound else None,  # the run knew of its socket, so the cleanup closed it
        "can bind": True if bound else None,
        "worker": False,
    }


class HoldsItsFirstShutdown(server_api.McpServer):
    """The lifespan shutdown of its first server, which uvicorn begins once it has closed the listener, is held.

    It is held until the test sets release. Every later server of the application shuts down as usual.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.shutting_down = threading.Event()  # the first server's shutdown has reached the hold
        self.release = threading.Event()
        self.servers = 0

    def _mcp_asgi_app(self) -> Any:
        app = super()._mcp_asgi_app()
        self.servers += 1
        if self.servers > 1:
            return app
        inner = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(starlette: Any) -> AsyncIterator[None]:
            async with inner(starlette):
                yield
            self.shutting_down.set()
            await asyncio.to_thread(self.release.wait, 30)  # in a thread of its own, so the worker's event loop is not blocked

        app.router.lifespan_context = lifespan
        return app


def test_abandonment_wins_and_a_restart_serves_on_the_same_port_while_the_old_worker_ends(sdk, no_thread_exceptions) -> None:
    before = logging_state()
    app = _with_server(HoldsItsFirstShutdown)
    app.mcp_start()
    first = app._mcp._mcp_run
    try:
        assert app.mcp_url is not None, app.mcp_status()
        app._mcp.MCP_STOP_TIMEOUT = 0.3  # for this stop alone, whose wait is meant to end while the worker is held
        app.mcp_stop()  # its wait ends while the shutdown is held, before the worker can record how it ended
        app._mcp.MCP_STOP_TIMEOUT = server_api.McpServer.MCP_STOP_TIMEOUT  # the second run's stop is meant to complete
        assert app._mcp.shutting_down.wait(30)  # uvicorn has closed the listener
        assert first.worker.is_alive()
        assert first.server.started  # uvicorn still says it started
        assert (first.stop_requested, first.abandoned, first.outcome) == (True, True, None)
        assert app.mcp_url is None
        status = app.mcp_status()
        assert status[0] == "No MCP server: it was stopped"
        assert f"The worker of run {first.number} was cancelled, and has not ended yet" in status
        app._mcp.mcp_port = first.port
        app.mcp_start()
        second = app._mcp._mcp_run
        assert second is not first
        assert app.mcp_url == f"http://127.0.0.1:{first.port}/mcp", app.mcp_status()
        assert ask(app.mcp_url, "help")["is_error"] is False  # while the old worker is still alive
        assert first.worker.is_alive()
        app._mcp.release.set()
        first.worker.join(timeout=30)
        assert not first.worker.is_alive()
        assert first.outcome == "cancelled"
        assert ask(app.mcp_url, "help")["is_error"] is False
        assert server_api._shared_logging.holds == 1  # the new run's
        assert propagating() == []
        app.mcp_stop()
        assert (second.outcome, second.abandoned) == ("stopped", False)
    finally:
        app._mcp.release.set()
        app.mcp_stop()  # the current run's: the second's, once the restart has made it
        for run in (first, app._mcp._mcp_run):  # so that no worker, nor the hold one still has, outlives the test on any path
            if run.worker is not None:
                run.worker.join(timeout=30)
    assert not first.worker.is_alive()
    assert not second.worker.is_alive()
    assert logging_state() == before


def test_completion_wins_when_the_worker_recorded_how_it_ended_before_the_wait_ended(
    sdk, no_thread_exceptions, monkeypatch
) -> None:
    before = logging_state()
    releases = mock.Mock(wraps=server_api._shared_logging.release)
    monkeypatch.setattr(server_api._shared_logging, "release", releases)
    entered, release = threading.Event(), threading.Event()
    app = RebuildApp(mcp_port=0)
    app._mcp.MCP_STOP_TIMEOUT = 0.3
    app.mcp_start()
    run = app._mcp._mcp_run
    worker = run.worker
    join = worker.join
    try:
        hold_the_worker_as_it_lets_go_of_the_logging(run, entered, release)

        def join_once_it_has_recorded(timeout: float | None = None) -> None:
            entered.wait(30)  # the worker has recorded "stopped", and waits before it lets go of the logging
            join(timeout)  # so this wait ends with the worker alive

        worker.join = join_once_it_has_recorded
        app.mcp_stop()
        assert entered.is_set()
        assert worker.is_alive()
        assert (run.outcome, run.abandoned) == ("stopped", False)  # it recorded how it ended first: not given up on
        assert server_api._shared_logging.holds == 1  # the worker's, which it lets go of itself
        releases.assert_not_called()
        status = app.mcp_status()
        assert status[0] == "No MCP server: it was stopped"
        assert not any("was cancelled" in line for line in status)
    finally:
        release.set()
        app.mcp_stop()
        join(timeout=30)
    assert not worker.is_alive()
    assert (run.outcome, run.abandoned) == ("stopped", False)
    releases.assert_called_once()
    assert logging_state() == before


def test_a_failure_after_readiness_is_reported_and_a_restart_serves_on_the_same_port(
    sdk, no_thread_exceptions, monkeypatch
) -> None:
    import uvicorn

    main_loop = uvicorn.Server.main_loop
    entered, fail = threading.Event(), threading.Event()
    gated: list[Any] = []

    async def fails_once_released(server: Any) -> None:
        if gated:  # every server after the first runs as usual
            await main_loop(server)
            return
        gated.append(server)
        entered.set()
        await asyncio.to_thread(fail.wait, 30)  # in a thread of its own, so the worker's event loop is not blocked
        raise RuntimeError("after startup")

    monkeypatch.setattr(uvicorn.Server, "main_loop", fails_once_released)
    before = logging_state()
    app = RebuildApp(mcp_port=0)
    app.mcp_start()
    first = app._mcp._mcp_run
    try:
        assert app.mcp_url is not None, app.mcp_status()  # mcp_start() returned with the server serving
        assert entered.wait(30)
        assert gated == [first.server]
        fail.set()
        first.worker.join(timeout=30)
        assert not first.worker.is_alive()
        assert app.mcp_url is None
        assert (first.outcome, first.detail, first.abandoned) == ("failed", "RuntimeError: after startup", False)
        assert app.mcp_status()[0] == "No MCP server: it failed (RuntimeError: after startup)"
        assert can_bind(first.port)  # the worker has ended, but nobody has stopped or restarted the server yet
        app._mcp.mcp_port = first.port
        app.mcp_start()
        assert app._mcp._mcp_run is not first
        assert first.stop_requested  # the start undid the old run first
        assert app.mcp_url == f"http://127.0.0.1:{first.port}/mcp", app.mcp_status()
        assert ask(app.mcp_url, "help")["is_error"] is False
        assert server_api._shared_logging.holds == 1  # the new run's
    finally:
        fail.set()
        app.mcp_stop()
        if first.worker is not None:
            first.worker.join(timeout=30)
    assert not first.worker.is_alive()
    assert logging_state() == before


def test_a_server_which_returns_before_it_has_started_has_failed(sdk, capsys, monkeypatch, no_thread_exceptions) -> None:
    import uvicorn

    class ReturnsAtOnce:
        """Stands in for uvicorn.Server: its run() returns at once, and it never starts."""

        def __init__(self, config: Any) -> None:
            self.config = config
            self.started = False
            self.should_exit = False

        def run(self, sockets: Any = None) -> None:
            return None

    monkeypatch.setattr(uvicorn, "Server", ReturnsAtOnce)
    app = RebuildApp(mcp_port=0)
    try:
        app.mcp_start()
        run = app._mcp._mcp_run
        run.worker.join(timeout=30)
        assert not run.worker.is_alive()
        assert (run.outcome, run.abandoned) == ("failed", False)
        assert run.detail == "the server returned before it had started"
        assert app.mcp_url is None
        assert app.mcp_status()[0] == f"No MCP server: {run.problem}"
        assert f"the server ended before it began serving: {run.detail}" in run.problem
        assert can_bind(run.port)
        assert capsys.readouterr().err == f"{run.problem}\n"
    finally:
        app.mcp_stop()  # the failed start stopped the run already; this matters only if it somehow did not


class NotesTheWorkersAsking:
    """Stands in for a run's lock, and notes when the run's worker asks for it."""

    def __init__(self, run: Any) -> None:
        self.run = run
        self.lock = run.lock
        self.worker_asked = threading.Event()

    def __enter__(self) -> Any:
        if threading.current_thread() is self.run.worker:
            self.worker_asked.set()
        return self.lock.__enter__()

    def __exit__(self, *exc_info: object) -> Any:
        return self.lock.__exit__(*exc_info)


def test_the_worker_records_how_it_ended_under_the_runs_lock(sdk, no_thread_exceptions) -> None:
    app = RebuildApp(mcp_port=0)
    app.mcp_start()
    run = app._mcp._mcp_run
    try:
        lock = run.lock
        watched = run.lock = NotesTheWorkersAsking(run)
        with lock:  # as mcp_stop() holds it while it decides whether it has given up on the worker
            run.server.should_exit = True
            assert watched.worker_asked.wait(30)
            assert run.outcome is None  # it asked for the lock before it recorded anything
            assert run.worker.is_alive()
        run.worker.join(timeout=30)
        assert not run.worker.is_alive()
        assert (run.outcome, run.detail) == ("stopped", None)
    finally:
        app.mcp_stop()
        if run.worker is not None:
            run.worker.join(timeout=30)


def test_a_stop_waits_for_the_worker_without_holding_the_runs_lock(sdk, no_thread_exceptions) -> None:
    app = RebuildApp(mcp_port=0)
    app.mcp_start()
    run = app._mcp._mcp_run
    worker = run.worker
    join = worker.join
    held_while_waiting: list[bool] = []

    def join_and_note(timeout: float | None = None) -> None:
        held_while_waiting.append(run.lock._is_owned())  # by this thread, the one which waits
        join(timeout)

    try:
        worker.join = join_and_note
        app.mcp_stop()
        assert held_while_waiting == [False]  # so the worker could record how it ended while it was waited for
    finally:
        app.mcp_stop()
        join(timeout=30)
    assert not worker.is_alive()
    assert (run.outcome, run.abandoned) == ("stopped", False)


@pytest.fixture
def fleet() -> Any:
    app = ex.FleetConsole(mcp_port=None, allow_cli_args=False)
    _snapshot_only(app)
    app.mcp_start()
    return app


def test_the_demonstration_is_described_without_an_error(fleet) -> None:
    snapshot = fleet._mcp.mcp_snapshot
    assert snapshot.error is None
    assert [command.name for command in snapshot.commands if command.error] == []
    assert_plain(snapshot)


def test_the_demonstration_has_every_kind_of_thing_to_describe(fleet) -> None:
    found = fleet._mcp.mcp_snapshot.descriptions
    categories = {command.category for command in fleet._mcp.mcp_snapshot.commands}
    assert {"Servers", "Deployments", "Plugins", "MCP"} <= categories
    assert {"server list", "server add", "server tag add"} <= set(found)
    # Usage says which arguments are required, how many values each takes, and which exclude each other.
    assert found["deploy"].usage == "Usage: deploy [-h] --version VERSION [--env {dev,staging,prod}] [--dry-run] service"
    assert found["logs"].usage == "Usage: logs [-h] [-n LINES] [--follow | --since SINCE] service"
    assert found["restart"].usage == "Usage: restart [-h] name{1..3}"
    assert found["scale"].usage == "Usage: scale [-h] service replicas"
    # The notes say the rest: a default, a type, and values which the application supplies.
    assert found["deploy"].notes == ('--env: parser default "dev"',)
    assert found["logs"].notes == ("-n, --lines: type int; parser default 10",)
    assert found["restart"].notes == ("name: its values come from the application and are not listed here",)
    assert found["scale"].notes == ("replicas: type int",)
    assert found["note"].has_parser is False
    assert found["status"].has_parser is False
    assert "mcp status" in found


def test_the_demonstration_loads_and_unloads_a_command_set(fleet) -> None:
    before = {command.name for command in fleet._mcp.mcp_snapshot.commands}
    fleet.onecmd_plus_hooks("plugin load backups")
    loaded = {command.name for command in fleet._mcp.mcp_snapshot.commands}
    assert loaded > before
    assert run_cmd(fleet, "backup api") == (["Would back up api."], [])
    assert run_cmd(fleet, "restore api") == (["Would restore api from its latest backup."], [])
    fleet.onecmd_plus_hooks("plugin unload backups")
    assert {command.name for command in fleet._mcp.mcp_snapshot.commands} == before


def test_the_demonstration_says_when_the_plugin_is_loaded_already_or_is_not_loaded(fleet) -> None:
    assert run_cmd(fleet, "plugin unload backups") == ([], ["The backups plugin is not loaded."])
    assert run_cmd(fleet, "plugin load backups") == (["Loaded the backups plugin: backup, restore."], [])
    assert run_cmd(fleet, "plugin load backups") == ([], ["The backups plugin is loaded already."])
    assert run_cmd(fleet, "plugin unload backups") == (["Unloaded the backups plugin."], [])
    assert run_cmd(fleet, "plugin unload backups") == ([], ["The backups plugin is not loaded."])


def test_the_demonstration_disables_and_enables_a_category(fleet) -> None:
    fleet.onecmd_plus_hooks("maintenance on")
    assert "deploy" not in {command.name for command in fleet._mcp.mcp_snapshot.commands}
    fleet.onecmd_plus_hooks("maintenance off")
    assert "deploy" in {command.name for command in fleet._mcp.mcp_snapshot.commands}


def test_added_server_is_listed_counted_and_offered_for_completion(fleet) -> None:
    assert run_cmd(fleet, "server add web-3 --region eu-west") == (["Would add web-3 in eu-west."], [])
    servers, errors = run_cmd(fleet, "server list")
    assert not errors
    assert [line.rstrip() for line in servers] == [
        "db-1  us-east  db",
        "web-1  us-east  web",
        "web-2  eu-west  web",
        "web-3  eu-west",
    ]
    assert run_cmd(fleet, "status") == (["4 servers, 2 deployed services."], [])
    assert fleet.complete("web", "restart web", 8, 11).to_strings() == ("web-1", "web-2", "web-3")


def test_server_tag_handler_dispatches_the_parsed_tag_operation() -> None:
    output = io.StringIO()
    fleet = ex.FleetConsole(stdout=output, mcp_port=None, allow_cli_args=False)
    parser = fleet.command_parsers.get(fleet.do_server).find_parser(["tag"])
    fleet.server_tag(parser.parse_args(["add", "db-1", "canary"]))
    assert output.getvalue().splitlines() == ["Would tag db-1 with canary."]


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("server tag add web-1 blue canary", "Would tag web-1 with blue, canary."),
        ("server tag remove web-2 web", "Would remove the tag web from web-2."),
        ("restart web-1 web-2", "Would restart web-1, web-2."),
        ("note rollout finished", "Would keep the note: rollout finished"),
        ("deploy api --version 2", "Would deploy api 2 to dev."),
        ("deploy api --version 2 --env prod --dry-run", "Would deploy api 2 to prod (dry run)."),
        ("logs api -n 5", "Would show the logs of api: last 5 lines."),
        ("logs api --since 10m", "Would show the logs of api: since 10m."),
        ("logs api --follow", "Would show the logs of api: follow."),
        ("scale api 4", "Would scale api to 4 replicas."),
    ],
)
def test_demonstration_commands_run_at_the_prompt(fleet, command: str, output: str) -> None:
    assert run_cmd(fleet, command) == ([output], [])


def test_mcp_status_prints_the_status_lines(fleet) -> None:
    expected = fleet.mcp_status()  # before: the command sees this description, and its end publishes the next
    generation = fleet._mcp.mcp_snapshot.generation
    out, _ = run_cmd(fleet, "mcp status")
    # A log record kept from an earlier test in this process is shown too, and it may be several lines: compare as lines.
    assert out == "\n".join(expected).splitlines()
    assert out[0].startswith("No MCP server")
    assert fleet._mcp.mcp_snapshot.generation == generation + 1


def test_main_without_the_sdk_says_how_to_install_it() -> None:
    done = run_without_sdk("raise SystemExit(ex.main([]))\n")
    assert done.returncode not in (0, 2)
    assert "uv run --extra mcp examples/mcp_server.py" in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1


def test_main_with_version_1_of_the_sdk_says_how_to_install_version_2(monkeypatch, capsys) -> None:
    # Where version 1 is installed, "mcp" imports but "mcp.server.mcpserver" does not, as in
    # test_the_sdk_check_wants_version_2_of_the_sdk.
    monkeypatch.setitem(sys.modules, "mcp", ModuleType("mcp"))
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)
    monkeypatch.setattr(sys, "stdin", io.StringIO("quit\n"))  # were the console to start, it would end at once
    assert ex.main([]) == 1
    captured = capsys.readouterr()
    assert "uv run --extra mcp examples/mcp_server.py" in captured.err
    assert captured.out == ""  # the console never started


def test_main_no_mcp_runs_without_a_server(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("quit\n"))
    assert ex.main(["--no-mcp"]) == 0
    assert "No MCP server" in capsys.readouterr().out


def test_main_no_mcp_runs_where_the_sdk_is_missing() -> None:
    done = run_without_sdk("import io\nsys.stdin = io.StringIO('quit\\n')\nraise SystemExit(ex.main(['--no-mcp']))\n")
    assert (done.returncode, done.stderr) == (0, "")


def test_main_serves_on_the_port_it_is_given(sdk, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("quit\n"))
    assert ex.main(["--mcp-port", "0"]) == 0
    assert "MCP server: http://127.0.0.1:" in capsys.readouterr().out


def test_main_refuses_a_port_which_is_not_a_number() -> None:
    with pytest.raises(SystemExit) as stopped:
        ex.main(["--mcp-port", "x"])
    assert stopped.value.code == 2


def test_concurrent_stop_releases_a_listener_still_starting(sdk, monkeypatch) -> None:
    app = cmd2.Cmd(mcp_port=0, allow_cli_args=False)
    start_entered = threading.Event()
    stop_attempted = threading.Event()
    stop_finished = threading.Event()
    start_serving = app._mcp._mcp_start_serving

    def pause_start(run) -> None:
        # The run exists but has not yet acquired its listener, worker or logging hold.
        start_entered.set()
        assert stop_attempted.wait(10)
        stop_finished.wait(0.2)  # Give an unsynchronized stop time to abandon the empty run.
        start_serving(run)

    def concurrent_stop() -> None:
        assert start_entered.wait(10)
        stop_attempted.set()
        app.mcp_stop()
        stop_finished.set()

    monkeypatch.setattr(app._mcp, "_mcp_start_serving", pause_start)
    with ThreadPoolExecutor(max_workers=1) as executor:
        stopped = executor.submit(concurrent_stop)
        app.mcp_start()
        stopped.result(timeout=10)

    run = app._mcp._mcp_run
    try:
        assert run.worker is not None
        assert not run.worker.is_alive()
        assert can_bind(run.port)
        assert app.mcp_url is None
        assert server_api._shared_logging.holds == 0
    finally:
        # Release a leaked worker even if this regression returns.
        if run.worker is not None and run.worker.is_alive():
            run.server.should_exit = True
            run.worker.join(10)
