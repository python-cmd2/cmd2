"""Unit/functional testing for prompt-toolkit tab completion functions in the cmd2.py module.

These are primarily tests related to prompt-toolkit completer functions which handle tab completion of cmd2/cmd commands,
file system paths, and shell commands.
"""

import argparse
import copy
import dataclasses
import enum
import os
import sys
from typing import NoReturn
from unittest import mock

import pytest
from prompt_toolkit.completion import get_common_complete_suffix
from prompt_toolkit.document import Document

import cmd2
from cmd2 import (
    Choices,
    CompletionItem,
    Completions,
    utils,
)
from cmd2.pt_utils import Cmd2Completer

from .conftest import (
    make_exes,
    normalize,
    run_cmd,
)


class SubcommandsExample(cmd2.Cmd):
    """Example cmd2 application where we a base command which has a couple subcommands
    and the "sport" subcommand has tab completion enabled.
    """

    sport_item_strs = ("Bat", "Basket", "Basketball", "Football", "Space Ball")

    # create the top-level parser for the base command
    base_parser = cmd2.Cmd2ArgumentParser()
    base_subparsers = base_parser.add_subparsers(title="subcommands", help="subcommand help")

    # create the parser for the "foo" subcommand
    parser_foo = base_subparsers.add_parser("foo", help="foo help")
    parser_foo.add_argument("-x", type=int, default=1, help="integer")
    parser_foo.add_argument("y", type=float, help="float")
    parser_foo.add_argument("input_file", type=str, help="Input File")

    # create the parser for the "bar" subcommand
    parser_bar = base_subparsers.add_parser("bar", help="bar help")

    bar_subparsers = parser_bar.add_subparsers(title="layer3", help="help for 3rd layer of commands")
    parser_bar.add_argument("z", help="string")

    bar_subparsers.add_parser("apple", help="apple help")
    bar_subparsers.add_parser("artichoke", help="artichoke help")
    bar_subparsers.add_parser("cranberries", help="cranberries help")

    # create the parser for the "sport" subcommand
    parser_sport = base_subparsers.add_parser("sport", help="sport help")
    sport_arg = parser_sport.add_argument("sport", help="Enter name of a sport", choices=sport_item_strs)

    # create the top-level parser for the alternate command
    # The alternate command doesn't provide its own help flag
    base2_parser = cmd2.Cmd2ArgumentParser(add_help=False)
    base2_subparsers = base2_parser.add_subparsers(title="subcommands", help="subcommand help")

    # create the parser for the "foo" subcommand
    parser_foo2 = base2_subparsers.add_parser("foo", help="foo help")
    parser_foo2.add_argument("-x", type=int, default=1, help="integer")
    parser_foo2.add_argument("y", type=float, help="float")
    parser_foo2.add_argument("input_file", type=str, help="Input File")

    # create the parser for the "bar" subcommand
    parser_bar2 = base2_subparsers.add_parser("bar", help="bar help")

    bar2_subparsers = parser_bar2.add_subparsers(title="layer3", help="help for 3rd layer of commands")
    parser_bar2.add_argument("z", help="string")

    bar2_subparsers.add_parser("apple", help="apple help")
    bar2_subparsers.add_parser("artichoke", help="artichoke help")
    bar2_subparsers.add_parser("cranberries", help="cranberries help")

    # create the parser for the "sport" subcommand
    parser_sport2 = base2_subparsers.add_parser("sport", help="sport help")
    sport2_arg = parser_sport2.add_argument("sport", help="Enter name of a sport", choices=sport_item_strs)

    def __init__(self) -> None:
        super().__init__()

    # subcommand functions for the base command
    def base_foo(self, args) -> None:
        """Foo subcommand of base command."""
        self.poutput(args.x * args.y)

    def base_bar(self, args) -> None:
        """Bar subcommand of base command."""
        self.poutput(f"(({args.z}))")

    def base_sport(self, args) -> None:
        """Sport subcommand of base command."""
        self.poutput(f"Sport is {args.sport}")

    # Set handler functions for the subcommands
    parser_foo.set_defaults(func=base_foo)
    parser_bar.set_defaults(func=base_bar)
    parser_sport.set_defaults(func=base_sport)

    @cmd2.with_argparser(base_parser)
    def do_base(self, args) -> None:
        """Base command help."""
        func = getattr(args, "func", None)
        if func is not None:
            # Call whatever subcommand function was selected
            func(self, args)
        else:
            # No subcommand was provided, so call help
            self.do_help("base")

    @cmd2.with_argparser(base2_parser)
    def do_alternate(self, args) -> None:
        """Alternate command help."""
        func = getattr(args, "func", None)
        if func is not None:
            # Call whatever subcommand function was selected
            func(self, args)
        else:
            # No subcommand was provided, so call help
            self.do_help("alternate")


# List of strings used with completion functions
food_item_strs = ["Pizza", "Ham", "Ham Sandwich", "Potato", 'Cheese "Pizza"']
sport_item_strs = ["Bat", "Basket", "Basketball", "Football", "Space Ball"]
delimited_strs = [
    "/home/user/file.txt",
    "/home/user/file space.txt",
    "/home/user/prog.c",
    "/home/other user/maps",
    "/home/other user/tests",
]


class CompletionsExample(cmd2.Cmd):
    """Example cmd2 application used to exercise tab completion tests"""

    def __init__(self) -> None:
        cmd2.Cmd.__init__(self, multiline_commands=["test_multiline"])
        self.foo = "bar"
        self.add_settable(
            utils.Settable(
                "foo",
                str,
                description="a test settable param",
                settable_object=self,
                completer=CompletionsExample.complete_foo_val,
            )
        )

    def do_test_basic(self, args) -> None:
        pass

    def complete_test_basic(self, text, line, begidx, endidx) -> Completions:
        return self.basic_complete(text, line, begidx, endidx, food_item_strs)

    def do_test_delimited(self, args) -> None:
        pass

    def complete_test_delimited(self, text, line, begidx, endidx) -> Completions:
        return self.delimiter_complete(text, line, begidx, endidx, delimited_strs, "/")

    def do_test_sort_key(self, args) -> None:
        pass

    def complete_test_sort_key(self, text, line, begidx, endidx) -> Completions:
        num_strs = ["file2", "file11", "file1"]
        return self.basic_complete(text, line, begidx, endidx, num_strs)

    def do_test_raise_exception(self, args) -> None:
        pass

    def complete_test_raise_exception(self, text, line, begidx, endidx) -> NoReturn:
        raise IndexError("You are out of bounds!!")

    def do_test_multiline(self, args) -> None:
        pass

    def complete_test_multiline(self, text, line, begidx, endidx) -> Completions:
        return self.basic_complete(text, line, begidx, endidx, sport_item_strs)

    def do_test_no_completer(self, args) -> None:
        """Completing this should result in completedefault() being called"""

    def complete_foo_val(self, text, line, begidx, endidx, arg_tokens) -> Completions:
        """Supports unit testing cmd2.Cmd2.complete_set_val to confirm it passes all tokens in the set command"""
        value = "SUCCESS" if "param" in arg_tokens else "FAIL"
        return Completions.from_values([value])

    def completedefault(self, *ignored) -> Completions:
        """Method called to complete an input line when no command-specific
        complete_*() method is available.

        """
        return Completions.from_values(["default"])


@pytest.fixture
def cmd_app():
    return CompletionsExample()


def test_command_completion(cmd_app) -> None:
    text = "run"
    line = text
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["run_pyscript", "run_script"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_command_completion_nomatch(cmd_app) -> None:
    text = "fakecommand"
    line = text
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions

    # ArgparseCompleter raises a _NoResultsError in this case
    assert "Hint" in completions.error


def test_complete_bogus_command(cmd_app) -> None:
    text = ""
    line = f"fizbuzz {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["default"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_complete_exception(cmd_app) -> None:
    text = ""
    line = f"test_raise_exception {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)

    assert not completions
    assert "IndexError" in completions.error


def test_complete_macro(base_app, request) -> None:
    # Create the macro
    out, _err = run_cmd(base_app, "macro create fake run_pyscript {1}")
    assert out == normalize("Macro 'fake' created")

    # Macros do path completion
    test_dir = os.path.dirname(request.module.__file__)

    text = os.path.join(test_dir, "s")
    line = f"fake {text}"

    endidx = len(line)
    begidx = endidx - len(text)

    expected = [text + "cript.py", text + "cript.txt", text + "cripts" + os.path.sep]
    completions = base_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_default_str_sort_key(cmd_app) -> None:
    text = ""
    line = f"test_sort_key {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    saved_sort_key = utils.DEFAULT_STR_SORT_KEY

    try:
        # First do alphabetical sorting
        utils.set_default_str_sort_key(utils.ALPHABETICAL_SORT_KEY)
        expected = ["file1", "file11", "file2"]
        completions = cmd_app.complete(text, line, begidx, endidx)
        assert completions.to_strings() == Completions.from_values(expected).to_strings()

        # Now switch to natural sorting
        utils.set_default_str_sort_key(utils.NATURAL_SORT_KEY)
        expected = ["file1", "file2", "file11"]
        completions = cmd_app.complete(text, line, begidx, endidx)
        assert completions.to_strings() == Completions.from_values(expected).to_strings()
    finally:
        utils.set_default_str_sort_key(saved_sort_key)


def test_help_completion(cmd_app) -> None:
    text = "h"
    line = f"help {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["help", "history"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_help_completion_empty_arg(cmd_app) -> None:
    text = ""
    line = f"help {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = cmd_app.get_visible_commands()
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_help_completion_nomatch(cmd_app) -> None:
    text = "fakecommand"
    line = f"help {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions


def test_set_allow_style_completion(cmd_app) -> None:
    """Confirm that completing allow_style presents AllowStyle strings"""
    text = ""
    line = "set allow_style"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = [val.name.lower() for val in cmd2.rich_utils.AllowStyle]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_set_bool_completion(cmd_app) -> None:
    """Confirm that completing a boolean Settable presents true and false strings"""
    text = ""
    line = "set debug"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["false", "true"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_shell_command_completion_shortcut(cmd_app) -> None:
    # Made sure ! runs a shell command and all matches start with ! since there
    # isn't a space between ! and the shell command. Display matches won't
    # begin with the !.
    if sys.platform == "win32":
        text = "!calc"
        expected_item = CompletionItem("!calc.exe", display="calc.exe")
    else:
        text = "!egr"
        expected_item = CompletionItem("!egrep", display="egrep")

    expected_completions = Completions([expected_item])

    line = text
    endidx = len(line)
    begidx = 0

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == expected_completions.to_strings()
    assert [item.display for item in completions] == [item.display for item in expected_completions]


def test_shell_command_completion_does_not_expand_wildcards(cmd_app) -> None:
    if sys.platform == "win32":
        text = "c*"
    else:
        text = "e*"

    line = f"shell {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # A wildcard is matched as a literal character, so this doesn't complete to commands like calc.exe or egrep
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions


@pytest.mark.parametrize("prefix", ["[ab]", "[!ab]"])
def test_shell_command_completion_literal_brackets_in_name(cmd_app, tmp_path, monkeypatch, prefix) -> None:
    make_exes(tmp_path, ("[ab]-tool", "[!ab]-tool", "a-tool", "c-tool"))
    monkeypatch.setenv("PATH", str(tmp_path))
    line = f"shell {prefix}"

    completions = cmd_app.shell_cmd_complete(prefix, line, len(line) - len(prefix), len(line))

    assert completions.to_strings() == (f"{prefix}-tool",)


def test_shell_command_completion_literal_brackets_in_path_directory(cmd_app, tmp_path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin[2026]"
    bin_dir.mkdir()
    make_exes(bin_dir, ("mytool", "other"))
    monkeypatch.setenv("PATH", str(bin_dir))
    text = "my"
    line = f"shell {text}"

    completions = cmd_app.shell_cmd_complete(text, line, len(line) - len(text), len(line))

    assert completions.to_strings() == ("mytool",)


def test_shell_command_completion_literal_brackets_in_given_path(cmd_app, tmp_path, monkeypatch) -> None:
    # Search text containing a path separator is completed from that path instead of from PATH
    bin_dir = tmp_path / "bin[2026]"
    bin_dir.mkdir()
    make_exes(bin_dir, ("[ab]-tool", "a-tool"))
    monkeypatch.setenv("PATH", "")
    text = str(bin_dir / "[ab]")
    line = f"shell {text}"

    completions = cmd_app.shell_cmd_complete(text, line, len(line) - len(text), len(line))

    assert completions.to_strings() == (str(bin_dir / "[ab]-tool"),)


@pytest.mark.parametrize("directory", ["./", ".//", None], ids=["relative", "repeated-separator", "absolute"])
def test_shell_command_completion_windows_forward_slashes(cmd_app, tmp_path, monkeypatch, directory) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make_exes(bin_dir, ("my-other.exe",))
    make_exes(tmp_path, ("mytool-one.exe", "mytool-two.exe"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(bin_dir))

    if directory is None:
        directory = tmp_path.as_posix() + "/"
    document = Document(f'shell "{directory}my')
    monkeypatch.setattr(os.path, "sep", "\\")
    monkeypatch.setattr(os.path, "altsep", "/")

    matches = list(Cmd2Completer(cmd_app).get_completions(document, None))

    assert get_common_complete_suffix(document, matches) == "tool-"
    completed_lines = {document.text_before_cursor[: match.start_position] + match.text for match in matches}

    # Each match closes the quote which the user opened and adds a trailing space
    assert completed_lines == {f'shell "{directory}mytool-one.exe" ', f'shell "{directory}mytool-two.exe" '}


@pytest.mark.skipif(sys.platform == "win32", reason="'*' and '?' are not legal in Windows file names")
@pytest.mark.parametrize("prefix", ["my*", "my?"])
def test_shell_command_completion_literal_wildcards_in_name(cmd_app, tmp_path, monkeypatch, prefix) -> None:
    make_exes(tmp_path, ("my*tool", "my?tool", "mytool", "myxtool"))
    monkeypatch.setenv("PATH", str(tmp_path))
    line = f"shell {prefix}"

    completions = cmd_app.shell_cmd_complete(prefix, line, len(line) - len(prefix), len(line))

    assert completions.to_strings() == (f"{prefix}tool",)


def test_shell_command_complete(cmd_app) -> None:
    if sys.platform == "win32":
        text = "c"
        expected = "calc.exe"
    else:
        text = "l"
        expected = "ls"

    line = f"shell {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert expected in completions.to_strings()


def test_shell_command_completion_nomatch(cmd_app) -> None:
    text = "zzzz"
    line = f"shell {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions


def test_shell_command_completion_does_not_complete_when_just_shell(cmd_app) -> None:
    text = ""
    line = f"shell {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions


def test_shell_command_completion_does_path_completion_when_after_command(cmd_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)

    text = os.path.join(test_dir, "conftest")
    line = f"shell cat {text}"

    endidx = len(line)
    begidx = endidx - len(text)

    expected = [text + ".py"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_shell_command_complete_in_path(cmd_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)

    text = os.path.join(test_dir, "s")
    line = f"shell {text}"

    endidx = len(line)
    begidx = endidx - len(text)

    # Since this will look for directories and executables in the given path,
    # we expect to see the scripts dir among the results
    expected = os.path.join(test_dir, "scripts" + os.path.sep)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert expected in completions.to_strings()


def test_path_completion_files_and_directories(cmd_app, request) -> None:
    """Test that directories include an ending slash and files do not."""
    test_dir = os.path.dirname(request.module.__file__)

    text = os.path.join(test_dir, "s")
    line = f"shell cat {text}"

    endidx = len(line)
    begidx = endidx - len(text)

    expected = [text + "cript.py", text + "cript.txt", text + "cripts" + os.path.sep]
    completions = cmd_app.path_complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


@pytest.mark.parametrize(("after_cursor", "expected"), [("", "~/tools/"), ("/file", "~/tools")])
def test_path_completion_forward_slashes_in_home_directory(cmd_app, tmp_path, monkeypatch, after_cursor, expected) -> None:
    (tmp_path / "tools").mkdir()
    monkeypatch.setenv("USERPROFILE" if sys.platform == "win32" else "HOME", str(tmp_path))
    monkeypatch.setattr(os.path, "sep", "\\")
    monkeypatch.setattr(os.path, "altsep", "/")
    text = "~/to"
    line = f"shell cat {text}{after_cursor}"

    completions = cmd_app.path_complete(text, line, len("shell cat "), len("shell cat ") + len(text))

    assert completions.to_strings() == (expected,)


def test_path_completion_nomatch(cmd_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)

    text = os.path.join(test_dir, "fakepath")
    line = f"shell cat {text}"

    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.path_complete(text, line, begidx, endidx)
    assert not completions


def test_path_completion_no_text(cmd_app) -> None:
    # Run path complete with no search text which should show what's in cwd
    text = ""
    line = f"shell ls {text}"
    endidx = len(line)
    begidx = endidx - len(text)
    completions_no_text = cmd_app.path_complete(text, line, begidx, endidx)

    # Run path complete with path set to the CWD
    text = os.getcwd() + os.path.sep
    line = f"shell ls {text}"
    endidx = len(line)
    begidx = endidx - len(text)
    completions_cwd = cmd_app.path_complete(text, line, begidx, endidx)

    # To compare matches, strip off the CWD from the front of completions_cwd.
    stripped_paths = [CompletionItem(value=item.text.replace(text, "", 1)) for item in completions_cwd]
    completions_cwd = dataclasses.replace(completions_cwd, items=stripped_paths)

    # Verify that the first test gave results for entries in the cwd
    assert completions_no_text == completions_cwd
    assert completions_cwd


def test_path_completion_no_path(cmd_app) -> None:
    # Run path complete with search text that isn't preceded by a path. This should use CWD as the path.
    text = "p"
    line = f"shell ls {text}"
    endidx = len(line)
    begidx = endidx - len(text)
    completions_no_text = cmd_app.path_complete(text, line, begidx, endidx)

    # Run path complete with path set to the CWD
    text = os.getcwd() + os.path.sep + text
    line = f"shell ls {text}"
    endidx = len(line)
    begidx = endidx - len(text)
    completions_cwd = cmd_app.path_complete(text, line, begidx, endidx)

    # To compare matches, strip off the CWD from the front of completions_cwd (leave the 's').
    stripped_paths = [CompletionItem(value=item.text.replace(text[:-1], "", 1)) for item in completions_cwd]
    completions_cwd = dataclasses.replace(completions_cwd, items=stripped_paths)

    # Verify that the first test gave results for entries in the cwd
    assert completions_no_text == completions_cwd
    assert completions_cwd


@pytest.mark.skipif(sys.platform == "win32", reason="this only applies on systems where the root directory is a slash")
def test_path_completion_cwd_is_root_dir(cmd_app) -> None:
    # Change our CWD to root dir
    cwd = os.getcwd()
    try:
        os.chdir(os.path.sep)

        text = ""
        line = f"shell ls {text}"
        endidx = len(line)
        begidx = endidx - len(text)
        completions = cmd_app.path_complete(text, line, begidx, endidx)

        # No match should start with a slash
        assert not any(item.text.startswith(os.path.sep) for item in completions)
    finally:
        # Restore CWD
        os.chdir(cwd)


def test_path_completion_does_not_expand_wildcards(cmd_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)

    text = os.path.join(test_dir, "c*")
    line = f"shell cat {text}"

    endidx = len(line)
    begidx = endidx - len(text)

    # A wildcard is matched as a literal character, so this doesn't complete to files like conftest.py
    completions = cmd_app.path_complete(text, line, begidx, endidx)
    assert not completions


@pytest.mark.skipif(sys.platform == "win32", reason="'*' and '?' are not legal in Windows file names")
@pytest.mark.parametrize("prefix", ["my*", "my?"])
def test_path_completion_literal_wildcards_in_filename(cmd_app, tmp_path, monkeypatch, prefix) -> None:
    for name in ("my*file.txt", "my?file.txt", "myfile.txt", "myxfile.txt"):
        (tmp_path / name).touch()
    monkeypatch.chdir(tmp_path)
    line = f"shell cat {prefix}"

    completions = cmd_app.path_complete(prefix, line, len(line) - len(prefix), len(line))

    assert completions.to_strings() == (f"{prefix}file.txt",)


@pytest.mark.skipif(sys.platform == "win32", reason="'*' and '?' are not legal in Windows file names")
@pytest.mark.parametrize("dir_name", ["project*", "project?"])
def test_path_completion_literal_wildcards_in_directory(cmd_app, tmp_path, monkeypatch, dir_name) -> None:
    # The wildcard in the directory name would also match this directory if it were expanded
    for cur_dir, file_name in ((dir_name, "target.txt"), ("project2", "tardy.txt")):
        (tmp_path / cur_dir).mkdir()
        (tmp_path / cur_dir / file_name).touch()
    monkeypatch.chdir(tmp_path)
    text = os.path.join(dir_name, "tar")
    line = f"shell cat {text}"

    completions = cmd_app.path_complete(text, line, len(line) - len(text), len(line))

    assert completions.to_strings() == (os.path.join(dir_name, "target.txt"),)


def test_path_completion_complete_user(cmd_app) -> None:
    import getpass

    user = getpass.getuser()

    text = f"~{user}"
    line = f"shell fake {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = text + os.path.sep
    completions = cmd_app.path_complete(text, line, begidx, endidx)
    assert expected in completions.to_strings()


def test_path_completion_user_path_expansion(cmd_app) -> None:
    # Run path with a tilde and a slash
    if sys.platform.startswith("win"):
        cmd = "dir"
    else:
        cmd = "ls"

    # Use a ~ which will be expanded into the user's home directory
    text = f"~{os.path.sep}"
    line = f"shell {cmd} {text}"
    endidx = len(line)
    begidx = endidx - len(text)
    completions_tilde_slash = cmd_app.path_complete(text, line, begidx, endidx)

    # To compare matches, strip off ~/ from the front of completions_tilde_slash.
    stripped_paths = [CompletionItem(value=item.text.replace(text, "", 1)) for item in completions_tilde_slash]
    completions_tilde_slash = dataclasses.replace(completions_tilde_slash, items=stripped_paths)

    # Run path complete on the user's home directory
    text = os.path.expanduser("~") + os.path.sep
    line = f"shell {cmd} {text}"
    endidx = len(line)
    begidx = endidx - len(text)
    completions_home = cmd_app.path_complete(text, line, begidx, endidx)

    # To compare matches, strip off user's home directory from the front of completions_home.
    stripped_paths = [CompletionItem(value=item.text.replace(text, "", 1)) for item in completions_home]
    completions_home = dataclasses.replace(completions_home, items=stripped_paths)

    assert completions_tilde_slash == completions_home


@pytest.mark.parametrize("prefix", ["[ab]", "[!ab]"])
def test_path_completion_literal_brackets_in_filename(cmd_app, tmp_path, monkeypatch, prefix) -> None:
    for name in ("[ab].txt", "[!ab].txt", "a.txt", "c.txt"):
        (tmp_path / name).touch()
    monkeypatch.chdir(tmp_path)
    line = f"shell cat {prefix}"

    completions = cmd_app.path_complete(prefix, line, len(line) - len(prefix), len(line))

    assert completions.to_strings() == (prefix + ".txt",)


@pytest.mark.parametrize("mode", ["absolute", "relative", "empty_cwd", "cwd_prefix", "tilde"])
def test_path_completion_literal_brackets_in_directory(cmd_app, tmp_path, monkeypatch, mode) -> None:
    directory = tmp_path / "project[2026]"
    directory.mkdir()
    (directory / "target.txt").touch()
    monkeypatch.chdir(tmp_path)
    if mode == "absolute":
        text = str(directory / "tar")
        expected = str(directory / "target.txt")
    elif mode == "relative":
        text = os.path.join(directory.name, "tar")
        expected = os.path.join(directory.name, "target.txt")
    elif mode == "tilde":
        monkeypatch.setenv("USERPROFILE" if sys.platform == "win32" else "HOME", str(directory))
        text = os.path.join("~", "tar")
        expected = os.path.join("~", "target.txt")
    else:
        monkeypatch.chdir(directory)
        text = "" if mode == "empty_cwd" else "tar"
        expected = "target.txt"
    line = f"shell cat {text}"

    completions = cmd_app.path_complete(text, line, len(line) - len(text), len(line))

    assert completions.to_strings() == (expected,)


def test_path_completion_literal_brackets_directory_filter(cmd_app, tmp_path, monkeypatch) -> None:
    (tmp_path / "[ab]-dir").mkdir()
    (tmp_path / "a-dir").mkdir()
    (tmp_path / "[ab]-file.txt").touch()
    monkeypatch.chdir(tmp_path)
    text = "[ab]"
    line = f"shell cat {text}"

    completions = cmd_app.path_complete(text, line, len(line) - len(text), len(line), path_filter=os.path.isdir)

    assert completions.to_strings() == ("[ab]-dir" + os.path.sep,)
    assert not completions.allow_finalization


def test_basic_completion(cmd_app) -> None:
    text = "P"
    line = f"list_food -f {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["Pizza", "Potato"]
    completions = cmd_app.basic_complete(text, line, begidx, endidx, food_item_strs)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_basic_completion_nomatch(cmd_app) -> None:
    text = "q"
    line = f"list_food -f {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.basic_complete(text, line, begidx, endidx, food_item_strs)
    assert not completions


def test_delimiter_completion_partial(cmd_app) -> None:
    """Test that a delimiter is added when an item has not been fully completed"""
    text = "/home/"
    line = f"command {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # All matches end with the delimiter
    expected_items = [
        CompletionItem("/home/other user/", display="other user/"),
        CompletionItem("/home/user/", display="user/"),
    ]
    expected_completions = Completions(expected_items)
    completions = cmd_app.delimiter_complete(text, line, begidx, endidx, delimited_strs, "/")

    assert completions.to_strings() == expected_completions.to_strings()
    assert [item.display for item in completions] == [item.display for item in expected_completions]


def test_delimiter_completion_full(cmd_app) -> None:
    """Test that no delimiter is added when an item has been fully completed"""
    text = "/home/other user/"
    line = f"command {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # No matches end with the delimiter
    expected_items = [
        CompletionItem("/home/other user/maps", display="maps"),
        CompletionItem("/home/other user/tests", display="tests"),
    ]
    expected_completions = Completions(expected_items)
    completions = cmd_app.delimiter_complete(text, line, begidx, endidx, delimited_strs, "/")

    assert completions.to_strings() == expected_completions.to_strings()
    assert [item.display for item in completions] == [item.display for item in expected_completions]


def test_delimiter_completion_nomatch(cmd_app) -> None:
    text = "/nothing_to_see"
    line = f"command {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.delimiter_complete(text, line, begidx, endidx, delimited_strs, "/")
    assert not completions


def test_tokens_for_completion_quoted(cmd_app) -> None:
    text = "Pi"
    line = f'list_food "{text}"'
    endidx = len(line)
    begidx = endidx

    expected_tokens = ["list_food", "Pi", ""]
    expected_raw_tokens = ["list_food", '"Pi"', ""]

    tokens, raw_tokens = cmd_app.tokens_for_completion(line, begidx, endidx)
    assert expected_tokens == tokens
    assert expected_raw_tokens == raw_tokens


def test_tokens_for_completion_unclosed_quote(cmd_app) -> None:
    text = "Pi"
    line = f'list_food "{text}'
    endidx = len(line)
    begidx = endidx - len(text)

    expected_tokens = ["list_food", "Pi"]
    expected_raw_tokens = ["list_food", '"Pi']

    tokens, raw_tokens = cmd_app.tokens_for_completion(line, begidx, endidx)
    assert expected_tokens == tokens
    assert expected_raw_tokens == raw_tokens


def test_tokens_for_completion_punctuation(cmd_app) -> None:
    """Test that redirectors and terminators are word delimiters"""
    text = "file"
    line = f"command | < ;>>{text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected_tokens = ["command", "|", "<", ";", ">>", "file"]
    expected_raw_tokens = ["command", "|", "<", ";", ">>", "file"]

    tokens, raw_tokens = cmd_app.tokens_for_completion(line, begidx, endidx)
    assert expected_tokens == tokens
    assert expected_raw_tokens == raw_tokens


def test_tokens_for_completion_quoted_punctuation(cmd_app) -> None:
    """Test that quoted punctuation characters are not word delimiters"""
    text = ">file"
    line = f'command "{text}'
    endidx = len(line)
    begidx = endidx - len(text)

    expected_tokens = ["command", ">file"]
    expected_raw_tokens = ["command", '">file']

    tokens, raw_tokens = cmd_app.tokens_for_completion(line, begidx, endidx)
    assert expected_tokens == tokens
    assert expected_raw_tokens == raw_tokens


def test_add_opening_quote_double_quote_added(cmd_app) -> None:
    text = "Ha"
    line = f"test_basic {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # At least one match has a space, so quote them all
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions._add_opening_quote
    assert completions._quote_char == '"'


def test_add_opening_quote_single_quote_added(cmd_app) -> None:
    text = "Ch"
    line = f"test_basic {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # At least one match contains a double quote, so quote them all with a single quote
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions._add_opening_quote
    assert completions._quote_char == "'"


def test_add_opening_quote_nothing_added(cmd_app) -> None:
    text = "P"
    line = f"test_basic {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # No matches have a space so don't quote them
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions._add_opening_quote
    assert not completions._quote_char


@pytest.mark.skipif(sys.platform == "win32", reason="some of these are illegal in Windows file names or not special there")
@pytest.mark.parametrize(
    ("name", "text", "quote_char"),
    [
        # Glob characters
        ("[ab].txt", "[ab", '"'),
        ("my*file.txt", "my*", '"'),
        ("my?file.txt", "my", '"'),
        # Characters which are shell syntax
        ("file(1).txt", "fi", '"'),
        ("a&b.txt", "a", '"'),
        ("semi;colon.txt", "se", '"'),
        ("{x,y}.txt", "", '"'),
        ("#autosave#", "", '"'),
        # A quote character is quoted with the other one
        ("it's.txt", "it", '"'),
        ('say"hi".txt', "say", "'"),
        # Characters which a shell still expands within double quotes
        ("cost$5.txt", "co", "'"),
        ("back`tick.txt", "ba", "'"),
        ("back\\slash.txt", "ba", "'"),
        ("cost[$5].txt", "", "'"),
    ],
)
def test_add_opening_quote_shell_special_path(cmd_app, tmp_path, monkeypatch, name, text, quote_char) -> None:
    (tmp_path / name).touch()
    monkeypatch.chdir(tmp_path)
    line = f"shell cat {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # The path has a character which is special to a shell, so quote it
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == (name,)
    assert completions._add_opening_quote
    assert completions._quote_char == quote_char


def test_add_opening_quote_shell_special_command(cmd_app, tmp_path, monkeypatch) -> None:
    make_exes(tmp_path, ["my&tool"])
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "my"
    line = f"shell {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # Shell commands completed from PATH are quoted like paths are
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == ("my&tool",)
    assert completions._add_opening_quote
    assert completions._quote_char == '"'


def test_add_opening_quote_unpaired_bracket(cmd_app, tmp_path, monkeypatch) -> None:
    # A '[' which isn't followed by a ']' is still a bad pattern to shells like zsh
    make_exes(tmp_path, ["g[", "git"])
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "g"
    line = f"shell {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert sorted(completions.to_strings()) == ["g[", "git"]
    assert completions._add_opening_quote
    assert completions._quote_char == '"'


@pytest.mark.parametrize(
    ("line_start", "quoted"),
    [
        # Arguments to the shell command and everything after a pipe are passed to a shell
        ("shell cat ", True),
        ("!cat ", True),
        ("help | cat ", True),
        ("help | cat -n ", True),
        ("help | cat > ", True),
        # Nothing else is, so these are only quoted if cmd2 would split a match
        ("edit ", False),
        ("run_script ", False),
        ("help > ", False),
        ("help >> ", False),
        ("raw_path ", False),
        ("help > out.txt | cat ", False),
    ],
)
def test_add_opening_quote_only_for_shell(tmp_path, monkeypatch, line_start, quoted) -> None:
    class RawPathApp(cmd2.Cmd):
        """Application with a command that receives its argument exactly as it was typed."""

        def do_raw_path(self, line: cmd2.Statement) -> None:
            self.poutput(line)

        complete_raw_path = cmd2.Cmd.path_complete

    (tmp_path / "notes[2026].txt").touch()
    monkeypatch.chdir(tmp_path)
    app = RawPathApp()
    text = "no"
    line = line_start + text
    endidx = len(line)
    begidx = endidx - len(text)

    completions = app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == ("notes[2026].txt",)
    assert completions._add_opening_quote == quoted
    assert completions._quote_char == ('"' if quoted else "")


def test_add_opening_quote_shell_command_after_pipe(cmd_app, tmp_path, monkeypatch) -> None:
    make_exes(tmp_path, ["my&tool"])
    monkeypatch.setenv("PATH", str(tmp_path))
    text = "my"
    line = f"help | {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == ("my&tool",)
    assert completions._add_opening_quote
    assert completions._quote_char == '"'


def test_add_opening_quote_space_outside_shell(cmd_app, tmp_path, monkeypatch) -> None:
    (tmp_path / "my notes.txt").touch()
    monkeypatch.chdir(tmp_path)
    text = "my"
    line = f"edit {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # A match with a space is quoted no matter which command it is for
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == ("my notes.txt",)
    assert completions._add_opening_quote
    assert completions._quote_char == '"'


def test_quote_for_shell_ignored_in_comparison() -> None:
    # This is an internal detail which must not make otherwise equal results differ
    assert Completions.from_values(["a"]) == dataclasses.replace(Completions.from_values(["a"]), _quote_for_shell=True)


class GlobChoicesApp(cmd2.Cmd):
    """Application with completion results containing glob characters which are not paths."""

    choices_parser = cmd2.Cmd2ArgumentParser()
    choices_parser.add_argument("item", choices=["all", "*", "pkg[extra]"])

    @cmd2.with_argparser(choices_parser, preserve_quotes=True)
    def do_pick(self, args: argparse.Namespace) -> None:
        self.poutput(f"picked {args.item}")


@pytest.mark.parametrize(("text", "expected"), [("pk", "pkg[extra]"), ("*", "*")])
def test_add_opening_quote_not_added_to_non_path(text, expected) -> None:
    app = GlobChoicesApp()
    line = f"pick {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # Only what is passed to a shell is quoted for one. Quoting this would break a command which preserves quotes.
    completions = app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == (expected,)
    assert not completions._add_opening_quote

    out, _err = run_cmd(app, f"pick {expected}")
    assert out == [f"picked {expected}"]


def test_add_opening_quote_not_added_to_command_name(cmd_app) -> None:
    # An alias name can have a glob character in it
    run_cmd(cmd_app, "alias create zz* help")
    text = "zz"
    line = text
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == ("zz*",)
    assert not completions._add_opening_quote


class SplitMatchesApp(cmd2.Cmd):
    """Application with completion results which have characters in them which split a command line."""

    def __init__(self, *choices: str) -> None:
        super().__init__(multiline_commands=["multiline"], terminators=[";", "&"])
        self.choices = choices

    def do_pick(self, statement: cmd2.Statement) -> None:
        self.poutput(statement.argv[1:])

    def complete_pick(self, text, line, begidx, endidx) -> Completions:
        return self.basic_complete(text, line, begidx, endidx, self.choices)

    do_multiline = do_pick
    complete_multiline = complete_pick


@pytest.mark.parametrize(
    ("choice", "quoted"),
    [
        ("a>b", '"a>b"'),
        ("a>>b", '"a>>b"'),
        ("a|b", '"a|b"'),
        ("a;b", '"a;b"'),
        ("a&b", '"a&b"'),
        ("a\tb", '"a\tb"'),
        ('a"b;', "'a\"b;'"),
        ("'a", '"\'a"'),
        ("'a'b", "\"'a'b\""),
        # The parser leaves these alone
        ("a's", "a's"),
        ("a#b", "a#b"),
        ('a="b>c;d"', 'a="b>c;d"'),
    ],
)
def test_completed_argument_stays_single(choice, quoted) -> None:
    app = SplitMatchesApp(choice)
    line = "pick "
    completions = list(Cmd2Completer(app).get_completions(Document(line), None))
    assert [completion.text for completion in completions] == [f"{quoted} "]

    out, err = run_cmd(app, line + completions[0].text)
    assert out == [str([choice])]
    assert not err


@pytest.mark.parametrize(
    ("line", "choices", "quoted"),
    [
        # Redirection characters are literal in the arguments of a multiline command, but a terminator is not
        ("multiline ", [">=", "a|b", "ab"], False),
        ("multiline ", ["a;b", "ab"], True),
        ("multiline x; ", ["a|b", "ab"], True),
        ("pick ", ["a|b", "ab"], True),
        # These have no other text which the character could split them from
        ("pick ", [">", ">>", "|", ";", "ab", ""], False),
    ],
)
def test_add_opening_quote_for_split_match(line, choices, quoted) -> None:
    app = SplitMatchesApp(*choices)
    completions = app.complete("", line, len(line), len(line))
    assert len(completions) == len(choices)
    assert completions._add_opening_quote == quoted


def test_add_opening_quote_redirection_target(cmd_app, tmp_path, monkeypatch) -> None:
    (tmp_path / "a;b.txt").touch()
    monkeypatch.chdir(tmp_path)
    line = "help > a"

    completions = cmd_app.complete("a", line, len(line) - 1, len(line))
    assert completions.to_strings() == ("a;b.txt",)
    assert completions._add_opening_quote


def test_add_opening_quote_glob_character_already_quoted(cmd_app, tmp_path, monkeypatch) -> None:
    (tmp_path / "[ab].txt").touch()
    monkeypatch.chdir(tmp_path)
    text = "[ab"
    line = f"shell cat '{text}"
    endidx = len(line)
    begidx = endidx - len(text)

    # The search text already has an opening quote, so keep using it
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == ("[ab].txt",)
    assert not completions._add_opening_quote
    assert completions._quote_char == "'"


def test_word_break_in_quote(cmd_app) -> None:
    """Test case where search text has a space and is in a quote."""

    # Cmd2Completer still performs word breaks after a quote. Since space
    # is word-break character, it says the search text starts at 'S' and
    # passes that to the complete() function.
    text = "S"
    line = 'test_basic "Ham S'
    endidx = len(line)
    begidx = endidx - len(text)

    # Since the search text is within an opening quote, cmd2 will rebuild
    # the whole search token as 'Ham S' and match it to 'Ham Sandwich'.
    # But before it returns the results back to Cmd2Completer, it removes
    # anything before the original search text since this is what Cmd2Completer
    # expects. Therefore the actual match text is 'Sandwich'.
    expected = ["Sandwich"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_no_completer(cmd_app) -> None:
    text = ""
    line = f"test_no_completer {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["default"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_word_break_in_command(cmd_app) -> None:
    text = ""
    line = f'"{text}'
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions


def test_complete_multiline_on_single_line(cmd_app) -> None:
    text = ""
    line = f"test_multiline {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["Basket", "Basketball", "Bat", "Football", "Space Ball"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_complete_multiline_on_multiple_lines(cmd_app) -> None:
    text = "Ba"
    line = f"test_multiline\n{text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["Bat", "Basket", "Basketball"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_completions_iteration() -> None:
    items = [CompletionItem(1), CompletionItem(2)]
    completions = Completions(items)

    # Test __iter__
    assert list(completions) == items

    # Test __reversed__
    assert list(reversed(completions)) == items[::-1]


def test_numeric_sorting() -> None:
    """Test that numbers and numeric strings are sorted numerically."""
    numbers = [5, 6, 4, 3, 7.2, 9.1]
    completions = Completions.from_values(numbers)
    assert [item.value for item in completions] == sorted(numbers)

    number_strs = ["5", "6", "4", "3", "7.2", "9.1"]
    completions = Completions.from_values(number_strs)
    assert list(completions.to_strings()) == sorted(number_strs, key=float)

    mixed = ["5", "6", "4", 3, "7.2", 9.1]
    completions = Completions.from_values(mixed)
    assert list(completions.to_strings()) == [str(v) for v in sorted(number_strs, key=float)]


def test_is_sorted() -> None:
    """Test that already sorted results are not re-sorted."""
    values = [5, 6, 4, 3]
    already_sorted = Completions.from_values(values, is_sorted=True)
    sorted_on_creation = Completions.from_values(values, is_sorted=False)

    assert already_sorted.to_strings() != sorted_on_creation.to_strings()
    assert [item.value for item in already_sorted] == values


@pytest.mark.parametrize(
    ("values", "numeric_display"),
    [
        ([2, 3], True),
        ([2, 3.7], True),
        ([2, "3"], True),
        ([2.2, "3.4"], True),
        ([2, "3g"], False),
        # The display_plain field strips off ANSI sequences
        (["\x1b[31m5\x1b[0m", "\x1b[32m9.2\x1b[0m"], True),
        (["\x1b[31mNOT_STRING\x1b[0m", "\x1b[32m9.2\x1b[0m"], False),
    ],
)
def test_numeric_display(values: list[int | float | str], numeric_display: bool) -> None:
    """Test setting of the Completions.numeric_display field."""
    completions = Completions.from_values(values)
    assert completions.numeric_display == numeric_display


def test_remove_duplicates() -> None:
    """Test that duplicate CompletionItems are removed."""

    # Create items which alter the fields used in CompletionItem.__eq__().
    orig_item = CompletionItem(value="orig item", display="orig display", display_meta="orig meta")
    new_value = dataclasses.replace(orig_item, value="new value")
    new_text = dataclasses.replace(orig_item, text="new text")
    new_display = dataclasses.replace(orig_item, display="new display")
    new_meta = dataclasses.replace(orig_item, display_meta="new meta")

    # Include each item twice.
    items = [orig_item, orig_item, new_value, new_value, new_text, new_text, new_display, new_display, new_meta, new_meta]
    completions = Completions(items)

    # Make sure we have exactly 1 of each item.
    assert len(completions) == 5
    assert orig_item in completions
    assert new_value in completions
    assert new_text in completions
    assert new_display in completions
    assert new_meta in completions


def test_completion_item_deepcopy() -> None:
    """Test that deepcopy of a CompletionItem preserves identity of its members."""

    class ComplexValue:
        pass

    value = ComplexValue()
    table_data = (ComplexValue(),)
    orig_item = CompletionItem(
        value=value,
        text="my_text",
        display="my_display",
        display_meta="my_meta",
        table_data=table_data,
    )

    # Perform deepcopy
    copied_item = copy.deepcopy(orig_item)

    # We should have a new object
    assert copied_item is not orig_item

    # But its member should be the same objects
    assert copied_item.value is orig_item.value
    assert copied_item.text is orig_item.text
    assert copied_item.display is orig_item.display
    assert copied_item.display_meta is orig_item.display_meta
    assert copied_item.table_data is orig_item.table_data


def test_plain_fields() -> None:
    """Test the plain text fields in CompletionItem."""
    display = "\x1b[31mApple\x1b[0m"
    display_meta = "\x1b[32mA tasty apple\x1b[0m"

    # Show that the plain fields remove the ANSI sequences.
    completion_item = CompletionItem("apple", display=display, display_meta=display_meta)
    assert completion_item.display == display
    assert completion_item.display_plain == "Apple"
    assert completion_item.display_meta == display_meta
    assert completion_item.display_meta_plain == "A tasty apple"


def test_clean_display() -> None:
    """Test display string cleaning in CompletionItem."""
    # Test all problematic characters being replaced by a single space.
    # Also verify that \r\n is replaced by a single space.
    display = "str1\r\nstr2\nstr3\rstr4\tstr5\fstr6\vstr7"
    expected = "str1 str2 str3 str4 str5 str6 str7"

    # Since display defaults to text if not provided, we test both text and display fields
    completion_item = CompletionItem("item", display=display, display_meta=display)
    assert completion_item.display == expected
    assert completion_item.display_meta == expected

    # Verify that text-derived display is also sanitized
    text = "item\nwith\nnewlines"
    expected_text_display = "item with newlines"
    completion_item = CompletionItem(text)
    assert completion_item.display == expected_text_display


def test_styled_completion_sort() -> None:
    """Test that sorting is done with the display_plain field."""

    # First sort with strings that include ANSI style sequences.
    red_apple = "\x1b[31mApple\x1b[0m"
    green_cherry = "\x1b[32mCherry\x1b[0m"
    blue_banana = "\x1b[34mBanana\x1b[0m"

    # This sorts by ASCII: [31m (Red), [32m (Green), [34m (Blue)
    unsorted_strs = [blue_banana, red_apple, green_cherry]
    sorted_strs = sorted(unsorted_strs, key=utils.DEFAULT_STR_SORT_KEY)
    assert sorted_strs == [red_apple, green_cherry, blue_banana]

    # Now create a Completions object with these values.
    unsorted_items = [
        CompletionItem("banana", display=blue_banana),
        CompletionItem("cherry", display=green_cherry),
        CompletionItem("apple", display=red_apple),
    ]

    completions = Completions(unsorted_items)

    # Expected order: Apple (A), Banana (B), Cherry (C)
    expected_plain = ["Apple", "Banana", "Cherry"]
    expected_styled = [red_apple, blue_banana, green_cherry]

    for index, item in enumerate(completions):
        # Prove the ANSI stripping worked correctly
        assert item.display_plain == expected_plain[index]

        # Prove the sort order used the plain text, not the ANSI codes
        assert item.display == expected_styled[index]

    # Prove the order of completions is not the same as the raw string sort order
    completion_displays = [item.display for item in completions]
    assert completion_displays != sorted_strs


# Used by redirect_complete tests
class RedirCompType(enum.Enum):
    SHELL_CMD = (1,)
    PATH = (2,)
    DEFAULT = (3,)
    NONE = 4


@pytest.mark.parametrize(
    ("line", "comp_type"),
    [
        ("fake", RedirCompType.DEFAULT),
        ("fake arg", RedirCompType.DEFAULT),
        ("fake |", RedirCompType.SHELL_CMD),
        ("fake | grep", RedirCompType.PATH),
        ("fake | grep arg", RedirCompType.PATH),
        ("fake | grep >", RedirCompType.PATH),
        ("fake | grep > >", RedirCompType.NONE),
        ("fake | grep > file", RedirCompType.NONE),
        ("fake | grep > file >", RedirCompType.NONE),
        ("fake | grep > file |", RedirCompType.SHELL_CMD),
        ("fake | grep > file | grep", RedirCompType.PATH),
        ("fake | |", RedirCompType.NONE),
        ("fake | >", RedirCompType.NONE),
        ("fake >", RedirCompType.PATH),
        ("fake >>", RedirCompType.PATH),
        ("fake > >", RedirCompType.NONE),
        ("fake > |", RedirCompType.SHELL_CMD),
        ("fake >> file |", RedirCompType.SHELL_CMD),
        ("fake >> file | grep", RedirCompType.PATH),
        ("fake > file", RedirCompType.NONE),
        ("fake > file >", RedirCompType.NONE),
        ("fake > file >>", RedirCompType.NONE),
    ],
)
def test_redirect_complete(cmd_app, monkeypatch, line, comp_type) -> None:
    # Test both cases of allow_redirection
    cmd_app.allow_redirection = True
    for _ in range(2):
        shell_cmd_complete_mock = mock.MagicMock(name="shell_cmd_complete", return_value=Completions())
        monkeypatch.setattr("cmd2.Cmd.shell_cmd_complete", shell_cmd_complete_mock)

        path_complete_mock = mock.MagicMock(name="path_complete", return_value=Completions())
        monkeypatch.setattr("cmd2.Cmd.path_complete", path_complete_mock)

        default_complete_mock = mock.MagicMock(name="fake_completer")

        text = ""
        line = f"{line} {text}"
        endidx = len(line)
        begidx = endidx - len(text)

        cmd_app._redirect_complete(text, line, begidx, endidx, default_complete_mock)

        if comp_type == RedirCompType.SHELL_CMD:
            shell_cmd_complete_mock.assert_called_once()
        elif comp_type == RedirCompType.PATH:
            path_complete_mock.assert_called_once()
        elif comp_type == RedirCompType.DEFAULT:
            default_complete_mock.assert_called_once()
        else:
            shell_cmd_complete_mock.assert_not_called()
            path_complete_mock.assert_not_called()
            default_complete_mock.assert_not_called()

        # Do the next test with allow_redirection as False
        cmd_app.allow_redirection = False
        if comp_type != RedirCompType.DEFAULT:
            comp_type = RedirCompType.NONE


def test_complete_set_value(cmd_app) -> None:
    text = ""
    line = f"set foo {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["SUCCESS"]
    completions = cmd_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()
    assert completions.hint.strip() == ""


def test_complete_set_value_invalid_settable(cmd_app) -> None:
    text = ""
    line = f"set fake {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = cmd_app.complete(text, line, begidx, endidx)
    assert not completions
    assert "fake is not a settable parameter" in completions.error


@pytest.fixture
def sc_app():
    c = SubcommandsExample()
    c.stdout = utils.StdSim(c.stdout)
    return c


def test_cmd2_subcommand_completion(sc_app) -> None:
    text = ""
    line = f"base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["bar", "foo", "sport"]
    completions = sc_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_cmd2_subcommand_completion_nomatch(sc_app) -> None:
    text = "z"
    line = f"base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = sc_app.complete(text, line, begidx, endidx)
    assert not completions


def test_help_subcommand_completion_multiple(sc_app) -> None:
    text = ""
    line = f"help base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["bar", "foo", "sport"]
    completions = sc_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_help_subcommand_completion_nomatch(sc_app) -> None:
    text = "z"
    line = f"help base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = sc_app.complete(text, line, begidx, endidx)
    assert not completions


def test_subcommand_tab_completion(sc_app) -> None:
    # This makes sure the correct completer for the sport subcommand is called
    text = "Foot"
    line = f"base sport {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["Football"]
    completions = sc_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_subcommand_tab_completion_with_no_completer(sc_app) -> None:
    # This tests what happens when a subcommand has no completer
    # In this case, the foo subcommand has no completer defined
    text = "Foot"
    line = f"base foo {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = sc_app.complete(text, line, begidx, endidx)
    assert not completions


####################################################


class SubcommandsWithUnknownExample(cmd2.Cmd):
    """Example cmd2 application where we a base command which has a couple subcommands
    and the "sport" subcommand has tab completion enabled.
    """

    def __init__(self) -> None:
        cmd2.Cmd.__init__(self)

    # subcommand functions for the base command
    def base_foo(self, args) -> None:
        """Foo subcommand of base command"""
        self.poutput(args.x * args.y)

    def base_bar(self, args) -> None:
        """Bar subcommand of base command"""
        self.poutput(f"(({args.z}))")

    def base_sport(self, args) -> None:
        """Sport subcommand of base command"""
        self.poutput(f"Sport is {args.sport}")

    # create the top-level parser for the base command
    base_parser = cmd2.Cmd2ArgumentParser()
    base_subparsers = base_parser.add_subparsers(title="subcommands", help="subcommand help")

    # create the parser for the "foo" subcommand
    parser_foo = base_subparsers.add_parser("foo", help="foo help")
    parser_foo.add_argument("-x", type=int, default=1, help="integer")
    parser_foo.add_argument("y", type=float, help="float")
    parser_foo.set_defaults(func=base_foo)

    # create the parser for the "bar" subcommand
    parser_bar = base_subparsers.add_parser("bar", help="bar help")
    parser_bar.add_argument("z", help="string")
    parser_bar.set_defaults(func=base_bar)

    # create the parser for the "sport" subcommand
    parser_sport = base_subparsers.add_parser("sport", help="sport help")
    sport_arg = parser_sport.add_argument("sport", help="Enter name of a sport", choices=sport_item_strs)

    @cmd2.with_argparser(base_parser, with_unknown_args=True)
    def do_base(self, args) -> None:
        """Base command help"""
        func = getattr(args, "func", None)
        if func is not None:
            # Call whatever subcommand function was selected
            func(self, args)
        else:
            # No subcommand was provided, so call help
            self.do_help("base")


@pytest.fixture
def scu_app():
    """Declare test fixture for with_argparser decorator"""
    return SubcommandsWithUnknownExample()


def test_subcmd_with_unknown_completion(scu_app) -> None:
    text = ""
    line = f"base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["bar", "foo", "sport"]
    completions = scu_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_subcmd_with_unknown_completion_nomatch(scu_app) -> None:
    text = "z"
    line = f"base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = scu_app.complete(text, line, begidx, endidx)
    assert not completions


def test_help_subcommand_completion_scu(scu_app) -> None:
    text = ""
    line = f"help base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["bar", "foo", "sport"]
    completions = scu_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_help_subcommand_completion_with_flags_before_command(scu_app) -> None:
    text = ""
    line = f"help -h -v base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["bar", "foo", "sport"]
    completions = scu_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_complete_help_subcommands_with_blank_command(scu_app) -> None:
    text = ""
    line = f'help "" {text}'
    endidx = len(line)
    begidx = endidx - len(text)

    completions = scu_app.complete(text, line, begidx, endidx)
    assert not completions


def test_help_subcommand_completion_nomatch_scu(scu_app) -> None:
    text = "z"
    line = f"help base {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = scu_app.complete(text, line, begidx, endidx)
    assert not completions


def test_subcommand_tab_completion_scu(scu_app) -> None:
    # This makes sure the correct completer for the sport subcommand is called
    text = "Foot"
    line = f"base sport {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    expected = ["Football"]
    completions = scu_app.complete(text, line, begidx, endidx)
    assert completions.to_strings() == Completions.from_values(expected).to_strings()


def test_subcommand_tab_completion_with_no_completer_scu(scu_app) -> None:
    # This tests what happens when a subcommand has no completer
    # In this case, the foo subcommand has no completer defined
    text = "Foot"
    line = f"base foo {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = scu_app.complete(text, line, begidx, endidx)
    assert not completions


def test_set_completion_item_text() -> None:
    """Test setting CompletionItem.text and how it affects CompletionItem.display."""
    value = 5

    # Don't provide text
    item = CompletionItem(value=value)
    assert item.text == str(value)

    # Provide text
    item = CompletionItem(value=value, text="my_text")
    assert item.text == "my_text"

    # Provide blank text
    item = CompletionItem(value=value, text="")
    assert item.text == ""


def test_replace_completion_item_text() -> None:
    """Test replacing the value of CompletionItem.text"""
    value = 5

    # Replace text value
    item = CompletionItem(value=value, text="my_text")
    updated_item = dataclasses.replace(item, text="new_text")
    assert item.text == "my_text"
    assert item.display == "my_text"

    # Text should be updated and display should be the same
    assert updated_item.text == "new_text"
    assert updated_item.display == "my_text"

    # Replace text value with blank
    item = CompletionItem(value=value, text="my_text")
    updated_item = dataclasses.replace(item, text="")
    assert item.text == "my_text"
    assert item.display == "my_text"

    # Text should be updated and display should be the same
    assert updated_item.text == ""
    assert updated_item.display == "my_text"


def test_set_completion_item_display() -> None:
    """Test setting CompletionItem.display and how it is affected by CompletionItem.text."""
    value = 5

    # Don't provide text or display
    value = 5
    item = CompletionItem(value=value)
    assert item.text == str(value)
    assert item.display == item.text

    # Don't provide display but provide text
    item = CompletionItem(value=value, text="my_text")
    assert item.text == "my_text"
    assert item.display == item.text

    # Provide display
    item = CompletionItem(value=value, text="my_text", display="my_display")
    assert item.text == "my_text"
    assert item.display == "my_display"

    # Provide blank display
    item = CompletionItem(value=value, text="my_text", display="")
    assert item.text == "my_text"
    assert item.display == ""


def test_replace_completion_item_display() -> None:
    """Test replacing the value of CompletionItem.display"""
    value = 5

    # Replace display value
    item = CompletionItem(value=value, display="my_display")
    updated_item = dataclasses.replace(item, display="new_display")

    assert item.display == "my_display"
    assert updated_item.display == "new_display"

    # Replace display value with blank
    item = CompletionItem(value=value, display="my_display")
    updated_item = dataclasses.replace(item, display="")

    assert item.display == "my_display"
    assert updated_item.display == ""


def test_full_prefix_removal() -> None:
    """Verify that Cmd._perform_completion() can clear item.text when
    text_to_remove matches item.text exactly. This occurs when completing
    a nested quoted string where the command line already contains the
    full unquoted content of the completion match.
    """

    class TestApp(cmd2.Cmd):
        def get_choices(self) -> Choices:
            """Return choices."""
            choices = [
                "'This is a single-quoted item'",
                '"This is a double-quoted item"',
            ]
            return cmd2.Choices.from_values(choices)

        parser = cmd2.Cmd2ArgumentParser()
        parser.add_argument("arg", choices_provider=get_choices)

        @cmd2.with_argparser(parser)
        def do_command(self, args: argparse.Namespace) -> None:
            """Test stuff."""

    # Test single-quoted item
    text = ""
    line = "command \"'This is a single-quoted item'"
    endidx = len(line)
    begidx = endidx

    app = TestApp()
    completions = app.complete(text, line, begidx, endidx)
    assert len(completions) == 1

    item = completions[0]
    assert item.text == ""

    # Test double-quoted item
    text = ""
    line = 'command \'"This is a double-quoted item"'
    endidx = len(line)
    begidx = endidx

    app = TestApp()
    completions = app.complete(text, line, begidx, endidx)
    assert len(completions) == 1

    item = completions[0]
    assert item.text == ""
