"""Cmd2 unit/functional testing"""

import argparse
import contextlib
import datetime as dt
import gc
import io
import itertools
import os
import signal
import subprocess
import sys
import tempfile
import threading
import weakref
from code import InteractiveConsole
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from types import MethodType, SimpleNamespace
from typing import (
    Any,
    NoReturn,
    TextIO,
    cast,
)
from unittest import mock

import pytest
from prompt_toolkit.application import create_app_session, get_app
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import DummyCompleter
from prompt_toolkit.input import DummyInput, create_pipe_input
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.shortcuts import CompleteStyle, PromptSession
from rich.style import Style
from rich.text import Text

import cmd2
from cmd2 import (
    COMMAND_NAME,
    Cmd2Style,
    Color,
    CommandSet,
    Completions,
    SubcommandRecord,
    constants,
    exceptions,
    plugin,
    stylize,
    utils,
)
from cmd2 import rich_utils as ru
from cmd2 import string_utils as su
from cmd2.py_bridge import PyBridge

from .conftest import (
    SHORTCUTS_TXT,
    interrupt_at,
    normalize,
    odd_file_names,
    run_cmd,
    verify_help_text,
    with_ansi_style,
)


def create_outsim_app():
    c = cmd2.Cmd()
    c.stdout = utils.StdSim(c.stdout)
    return c


@pytest.fixture
def outsim_app():
    return create_outsim_app()


def test_version(base_app) -> None:
    assert cmd2.__version__


def test_complete_in_thread() -> None:
    # Test default
    app_default = cmd2.Cmd()
    assert app_default.main_session.complete_in_thread is True

    # Test True
    app_true = cmd2.Cmd(complete_in_thread=True)
    assert app_true.main_session.complete_in_thread is True

    # Test False
    app_false = cmd2.Cmd(complete_in_thread=False)
    assert app_false.main_session.complete_in_thread is False


def test_not_in_main_thread(base_app, capsys) -> None:
    import threading

    # Mock threading.main_thread() to return our fake thread
    saved_main_thread = threading.main_thread
    fake_main = threading.Thread()
    threading.main_thread = mock.MagicMock(name="main_thread", return_value=fake_main)

    with pytest.raises(RuntimeError) as excinfo:
        base_app.cmdloop()

    # Restore threading.main_thread()
    threading.main_thread = saved_main_thread
    assert "cmdloop must be run in the main thread" in str(excinfo.value)


def test_empty_statement(base_app) -> None:
    out, _err = run_cmd(base_app, "")
    expected = normalize("")
    assert out == expected


def test_base_help(base_app) -> None:
    out, _err = run_cmd(base_app, "help")
    assert base_app.last_result is True
    verify_help_text(base_app, out)


def test_base_help_verbose(base_app) -> None:
    out, _err = run_cmd(base_app, "help -v")
    assert base_app.last_result is True
    verify_help_text(base_app, out)

    # Make sure :param type lines are filtered out of help summary
    help_doc = base_app.do_help.__func__.__doc__
    help_doc += "\n:param fake param"
    base_app.do_help.__func__.__doc__ = help_doc

    out, _err = run_cmd(base_app, "help --verbose")
    assert base_app.last_result is True
    verify_help_text(base_app, out)
    assert ":param" not in "".join(out)


def test_base_argparse_help(base_app) -> None:
    # Verify that "set -h" gives the same output as "help set" and that it starts in a way that makes sense
    out1, _err1 = run_cmd(base_app, "set -h")
    out2, _err2 = run_cmd(base_app, "help set")

    assert out1 == out2
    assert out1[0].startswith("Usage: set")
    assert out1[1] == ""
    assert out1[2].startswith("Set a settable parameter")


def test_base_invalid_option(base_app) -> None:
    _out, err = run_cmd(base_app, "set -z")
    assert err[0] == "Usage: set [-h] [param] [value]"
    assert "Error: unrecognized arguments: -z" in err[1]


def test_base_shortcuts(base_app) -> None:
    out, _err = run_cmd(base_app, "shortcuts")
    expected = normalize(SHORTCUTS_TXT)
    assert out == expected
    assert base_app.last_result is True


def test_command_starts_with_shortcut() -> None:
    expected_err = "Invalid command name 'help'"
    with pytest.raises(ValueError, match=expected_err):
        cmd2.Cmd(shortcuts={"help": "fake"})


def test_base_set(base_app) -> None:
    # Make sure all settables appear in output.
    out, _err = run_cmd(base_app, "set")
    settables = sorted(base_app.settables.keys())

    # The settables will appear in order in the table.
    # Go line-by-line until all settables are found.
    for line in out:
        if not settables:
            break
        if line.lstrip().startswith(settables[0]):
            settables.pop(0)

    # This will be empty if we found all settables in the output.
    assert not settables

    # Make sure all settables appear in last_result.
    assert len(base_app.last_result) == len(base_app.settables)
    for param in base_app.last_result:
        assert base_app.last_result[param] == base_app.settables[param].value


def test_set(base_app) -> None:
    out, err = run_cmd(base_app, "set quiet True")
    assert not out
    assert base_app.last_result is True

    # Test quiet respect
    out, err = run_cmd(base_app, "set timing False")
    assert not out
    assert not err
    assert base_app.last_result is True

    # Show one settable (this always goes to out)
    line_found = False
    out, _err = run_cmd(base_app, "set quiet")
    for line in out:
        if "quiet" in line and "True" in line and "False" not in line:
            line_found = True
            break

    assert line_found
    assert len(base_app.last_result) == 1
    assert base_app.last_result["quiet"] is True
    base_app.quiet = False


def test_set_val_empty(base_app) -> None:
    base_app.editor = "fake"
    _out, _err = run_cmd(base_app, 'set editor ""')
    assert base_app.editor == ""
    assert base_app.last_result is True


def test_set_val_is_flag(base_app) -> None:
    base_app.editor = "fake"
    _out, _err = run_cmd(base_app, 'set editor "-h"')
    assert base_app.editor == "-h"
    assert base_app.last_result is True


def test_set_not_supported(base_app) -> None:
    _out, err = run_cmd(base_app, "set qqq True")
    expected = normalize(
        """
Parameter 'qqq' not supported (type 'set' for list of parameters).
"""
    )
    assert err == expected
    assert base_app.last_result is False


def test_set_no_settables(base_app) -> None:
    base_app._settables.clear()
    _out, err = run_cmd(base_app, "set quiet True")
    expected = normalize("There are no settable parameters")
    assert err == expected
    assert base_app.last_result is False


@pytest.mark.parametrize(
    ("new_val", "is_valid", "expected"),
    [
        (ru.AllowStyle.NEVER, True, ru.AllowStyle.NEVER),
        ("neVeR", True, ru.AllowStyle.NEVER),
        (ru.AllowStyle.TERMINAL, True, ru.AllowStyle.TERMINAL),
        ("TeRMInal", True, ru.AllowStyle.TERMINAL),
        (ru.AllowStyle.ALWAYS, True, ru.AllowStyle.ALWAYS),
        ("AlWaYs", True, ru.AllowStyle.ALWAYS),
        ("invalid", False, ru.AllowStyle.TERMINAL),
    ],
)
@with_ansi_style(ru.AllowStyle.TERMINAL)
def test_set_allow_style(base_app: cmd2.Cmd, new_val: str, is_valid: bool, expected: ru.AllowStyle) -> None:
    from cmd2.pt_utils import pt_resolve_color_depth

    # Use the set command to alter allow_style
    out, err = run_cmd(base_app, f"set allow_style {new_val}")
    assert base_app.last_result is is_valid

    # Verify the results
    assert expected == ru.ALLOW_STYLE
    if is_valid:
        assert out
        assert not err
        assert base_app.main_session.color_depth == pt_resolve_color_depth()


def test_set_traceback_show_locals(base_app: cmd2.Cmd) -> None:
    """Test the set command for reading and setting traceback_show_locals."""
    import inspect

    from rich.traceback import Traceback

    # Get Traceback's default value for "show_locals"
    traceback_sig = inspect.signature(Traceback.__init__)
    default_val = traceback_sig.parameters["show_locals"].default

    # Clear any existing value
    base_app.traceback_kwargs.pop("show_locals", None)
    assert "show_locals" not in base_app.traceback_kwargs

    # Test that we receive the default value if not present
    orig_val = base_app.traceback_show_locals
    assert orig_val is default_val
    assert "show_locals" not in base_app.traceback_kwargs

    # Test setting it
    new_val = not orig_val
    run_cmd(base_app, f"set traceback_show_locals {new_val}")
    assert base_app.traceback_show_locals is new_val
    assert base_app.traceback_kwargs["show_locals"] is new_val

    # Test invalid input
    _out, err = run_cmd(base_app, "set traceback_show_locals invalid")
    assert base_app.last_result is False
    assert "must be True or False (case-insensitive)" in err[0]


def test_set_traceback_width(base_app: cmd2.Cmd) -> None:
    """Test the set command for reading and setting traceback_width."""

    import inspect

    from rich.traceback import Traceback

    # Get Traceback's default value for "width"
    traceback_sig = inspect.signature(Traceback.__init__)
    default_val = traceback_sig.parameters["width"].default

    # Clear any existing value
    base_app.traceback_kwargs.pop("width", None)
    assert "width" not in base_app.traceback_kwargs

    # Test that we receive the default value if not present
    orig_val = base_app.traceback_width
    assert orig_val == default_val
    assert "width" not in base_app.traceback_kwargs

    # Test setting it to an integer (handling case where orig_val is None)
    new_val = (orig_val or 0) + 100
    run_cmd(base_app, f"set traceback_width {new_val}")
    assert base_app.traceback_width == new_val
    assert base_app.traceback_kwargs["width"] == new_val

    # Test setting to "None" (case-insensitive)
    run_cmd(base_app, "set traceback_width None")
    assert base_app.traceback_width is None
    assert base_app.traceback_kwargs["width"] is None  # type: ignore[unreachable]

    run_cmd(base_app, "set traceback_width none")
    assert base_app.traceback_width is None

    # Test invalid input
    _out, err = run_cmd(base_app, "set traceback_width invalid")
    assert base_app.last_result is False
    assert "must be an integer or None" in err[0]


@pytest.mark.parametrize("use_iterator", [False, True])
def test_set_with_choices(base_app, use_iterator: bool) -> None:
    """Test choices validation of Settables"""
    fake_choices = ["valid", "choices"]
    base_app.fake = fake_choices[0]

    fake_settable = cmd2.Settable(
        "fake",
        type(base_app.fake),
        "fake description",
        base_app,
        choices=iter(fake_choices) if use_iterator else fake_choices,
    )
    base_app.add_settable(fake_settable)

    # Repeated completion must not consume the choices used for validation.
    line = "set fake "
    for _ in range(2):
        completions = base_app.complete("", line, len(line), len(line))
        assert sorted(completions.to_strings()) == sorted(fake_choices)

    # Every choice remains valid after previous successful assignments.
    for value in [fake_choices[1], fake_choices[0], fake_choices[1]]:
        out, err = run_cmd(base_app, f"set fake {value}")
        assert base_app.last_result is True
        assert not err
        assert out[0].startswith("fake")
        assert out[0].endswith(f"─> {value!r}")

    # Try an invalid choice
    _out, err = run_cmd(base_app, "set fake bad_value")
    assert base_app.last_result is False
    assert err[0].startswith("Error setting fake: invalid choice")
    assert all(repr(value) in err[0] for value in fake_choices)

    # An invalid assignment must not consume the allowed choices either.
    _out, err = run_cmd(base_app, f"set fake {fake_choices[0]}")
    assert base_app.last_result is True
    assert not err


def test_set_with_rich_description(base_app) -> None:
    """Test with rich Text description."""
    description = "Rich text description"
    base_app.rich_settable = "old"
    rich_settable = cmd2.Settable(
        "rich_settable", type(base_app.rich_settable), Text(description, Style(color="red", bold=True)), base_app
    )
    base_app.add_settable(rich_settable)

    # Try see list settables info
    out, err = run_cmd(base_app, "set rich_settable")
    assert not err
    name, value, text = out[-1].strip().split(maxsplit=2)
    assert name == "rich_settable"
    assert value == "old"
    assert text == description

    # Try to set a valid value
    out, err = run_cmd(base_app, "set rich_settable new")
    assert base_app.last_result is True
    assert not err
    assert out[0].startswith("rich_settable")
    assert out[0].endswith("─> 'new'")


class OnChangeHookApp(cmd2.Cmd):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.add_settable(utils.Settable("quiet", bool, "my description", self, onchange_cb=self._onchange_quiet))

    def _onchange_quiet(self, name, old, new) -> None:
        """Runs when quiet is changed via set command"""
        self.poutput("You changed " + name)


@pytest.fixture
def onchange_app():
    return OnChangeHookApp()


def test_set_onchange_hook(onchange_app) -> None:
    out, err = run_cmd(onchange_app, "set quiet True")
    assert out == ["You changed quiet"]
    # quiet: False -> True is not shown because quiet is now True
    assert not err
    assert onchange_app.last_result is True


def test_base_shell(base_app, monkeypatch) -> None:
    m = mock.Mock()
    monkeypatch.setattr("{}.Popen".format("subprocess"), m)
    out, _err = run_cmd(base_app, "shell echo a")
    assert out == []
    assert m.called


def test_shell_last_result(base_app) -> None:
    base_app.last_result = None
    run_cmd(base_app, "shell fake")
    assert base_app.last_result is not None


def test_shell_manual_call(base_app) -> None:
    # Verifies crash from Issue #986 doesn't happen
    cmds = ['echo "hi"', 'echo "there"', 'echo "cmd2!"']
    cmd = ";".join(cmds)

    base_app.do_shell(cmd)

    cmd = "&&".join(cmds)

    base_app.do_shell(cmd)


@pytest.mark.parametrize(
    "command",
    [
        'ls "my dir"/*.txt',
        'ls "my dir" /*.txt',
        "echo 'it'\\''s'",
        """echo "a"'b'""",
        "ls -- -x",
        "ls -- -- -x",
        "ls ls -- ls",
        "ls --",
    ],
)
def test_shell_command_as_typed(base_app, monkeypatch, command) -> None:
    """The shell gets no whitespace after a closing quote unless the user typed some, and argparse drops nothing."""
    shell_mock = mock.MagicMock(name="_run_shell_command")
    monkeypatch.setattr("cmd2.Cmd._run_shell_command", shell_mock)

    run_cmd(base_app, f"!{command}")
    shell_mock.assert_called_once_with(command)


def test_shell_expands_user_before_adjoining_text(base_app, monkeypatch) -> None:
    shell_mock = mock.MagicMock(name="_run_shell_command")
    monkeypatch.setattr("cmd2.Cmd._run_shell_command", shell_mock)

    run_cmd(base_app, '!ls "~/my dir"/*.txt')
    shell_mock.assert_called_once_with(f'ls "{os.path.expanduser("~/my dir")}"/*.txt')


def test_shell_args_from_file(monkeypatch, tmp_path) -> None:
    """The shell gets the arguments which the parser read from a file instead of the name of the file."""

    class FileArgumentParser(cmd2.Cmd2ArgumentParser):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, fromfile_prefix_chars="@", **kwargs)

    monkeypatch.setattr("cmd2.argparse_utils.DEFAULT_ARGUMENT_PARSER", FileArgumentParser)
    app = cmd2.Cmd()
    shell_mock = mock.MagicMock(name="_run_shell_command")
    monkeypatch.setattr(app, "_run_shell_command", shell_mock)

    (tmp_path / "args.txt").write_text("a\nb\nc\n")
    monkeypatch.chdir(tmp_path)
    run_cmd(app, "!echo @args.txt")
    shell_mock.assert_called_once_with("echo a b c")


def pipeline_stdout(pipeline) -> tuple[io.TextIOWrapper, int]:
    """Return a stdout that writes to pipeline's consumer, as cmd2 builds one, and the pipe's read end."""
    read_fd, write_fd = os.pipe()
    writer = cmd2.utils._PipelineWriter(write_fd, pipeline)
    return io.TextIOWrapper(io.BufferedWriter(writer), encoding="utf-8"), read_fd


def read_all(fd: int) -> bytes:
    data = b""
    while chunk := os.read(fd, 65536):
        data += chunk
    os.close(fd)
    return data


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_shell_falls_back_to_own_group_when_pipeline_exited(base_app, tmp_path) -> None:
    import contextlib
    import subprocess
    from unittest import mock

    # A group whose only member has exited cannot be joined. The consumer of a terminal pipeline can exit between the check and
    # the spawn, like `shell sleep 1 | true`.
    leader = subprocess.Popen([sys.executable, "-c", "pass"], process_group=0)
    leader.wait()
    lent = []

    @contextlib.contextmanager
    def _lend_terminal():
        lent.append(True)
        try:
            yield
        finally:
            lent.pop()

    # The retry runs in our own group, so the terminal has to come back from the dead pipeline first. Otherwise the command
    # stops with SIGTTIN on its first terminal read.
    spawned_while_lent = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        spawned_while_lent.append(bool(lent))
        return real_popen(*args, **kwargs)

    pipeline = mock.Mock(_terminal_group=leader.pid, _lend_terminal=_lend_terminal, _suspension=contextlib.nullcontext)
    base_app._cur_pipe_proc_reader = pipeline
    base_app.stdout, read_fd = pipeline_stdout(pipeline)
    with mock.patch("subprocess.Popen", popen):
        base_app.do_shell("echo joined")
    base_app.stdout.close()
    assert read_all(read_fd) == b"joined\n"
    assert base_app.last_result == 0
    assert spawned_while_lent == [True, False]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_shell_reads_the_pipelines_group_once(base_app) -> None:
    """The pipeline's watcher can reap the consumer at any moment, after which it has no group to join.

    Deciding to join from one reading and joining with another could spawn the command in
    cmd2's own group while treating it as the pipeline's: Ctrl-Z would then stop cmd2 itself.
    """
    import contextlib
    import subprocess
    from unittest import mock

    leader = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], process_group=0)
    spawned = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        spawned.append(kwargs)
        return real_popen(*args, **kwargs)

    pipeline = mock.Mock(_lend_terminal=contextlib.nullcontext, _suspension=contextlib.nullcontext)
    # The consumer is reaped right after the first reading.
    type(pipeline)._terminal_group = mock.PropertyMock(side_effect=[leader.pid, None, None])
    base_app._cur_pipe_proc_reader = pipeline
    base_app.stdout, read_fd = pipeline_stdout(pipeline)
    try:
        with mock.patch("subprocess.Popen", popen):
            base_app.do_shell("echo joined")
        assert spawned[0]["process_group"] == leader.pid
        base_app.stdout.close()
        assert read_all(read_fd) == b"joined\n"
    finally:
        leader.kill()
        leader.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell executable")
def test_shell_permission_error_unrelated_to_pipeline(base_app, tmp_path, monkeypatch) -> None:
    unusable_shell = tmp_path / "shell"
    unusable_shell.write_text("#!/bin/sh\n")
    unusable_shell.chmod(0o644)
    monkeypatch.setenv("SHELL", str(unusable_shell))
    with pytest.raises(PermissionError):
        base_app.do_shell("echo hi")


def test_base_error(base_app) -> None:
    _out, err = run_cmd(base_app, "meow")
    assert "is not a recognized command" in err[0]


def test_base_error_suggest_command(base_app) -> None:
    try:
        old_suggest_similar_command = base_app.suggest_similar_command
        base_app.suggest_similar_command = True
        _out, err = run_cmd(base_app, "historic")
        assert "history" in err[1]
    finally:
        base_app.suggest_similar_command = old_suggest_similar_command


def test_run_script(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "script.txt")

    assert base_app._script_dir == []
    assert base_app._current_script_dir is None

    # Get output out the script
    script_out, script_err = run_cmd(base_app, f"run_script {filename}")
    assert base_app.last_result is True

    assert base_app._script_dir == []
    assert base_app._current_script_dir is None

    # Now run the commands manually and compare their output to script's
    with open(filename, encoding="utf-8") as file:
        script_commands = file.read().splitlines()

    manual_out = []
    manual_err = []
    for cmdline in script_commands:
        out, err = run_cmd(base_app, cmdline)
        manual_out.extend(out)
        manual_err.extend(err)

    assert script_out == manual_out
    assert script_err == manual_err


def test_run_script_with_empty_args(base_app) -> None:
    _out, err = run_cmd(base_app, "run_script")
    assert "the following arguments are required" in err[1]
    assert base_app.last_result is None


def test_run_script_with_invalid_file(base_app, request) -> None:
    # Path does not exist
    _out, err = run_cmd(base_app, "run_script does_not_exist.txt")
    assert "Problem accessing script from " in err[0]
    assert base_app.last_result is False

    # Path is a directory
    test_dir = os.path.dirname(request.module.__file__)
    _out, err = run_cmd(base_app, f"run_script {test_dir}")
    assert "Problem accessing script from " in err[0]
    assert base_app.last_result is False


def test_run_script_with_directory_of_no_size(base_app, tmp_path, monkeypatch) -> None:
    """A directory which reports a size of zero is still not an empty script.

    Windows reported that size in CI for the directory these tests are in, and run_script said nothing.
    """
    monkeypatch.setattr(os.path, "getsize", lambda path: 0)

    _out, err = run_cmd(base_app, f"run_script {su.quote(str(tmp_path))}")

    assert "Problem accessing script from " in err[0]
    assert "is a directory" in err[0]
    assert base_app.last_result is False


def test_run_script_with_empty_file(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "scripts", "empty.txt")
    out, err = run_cmd(base_app, f"run_script {filename}")
    assert not out
    assert not err
    assert base_app.last_result is True


def test_run_script_with_binary_file(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "scripts", "binary.bin")
    _out, err = run_cmd(base_app, f"run_script {filename}")
    assert "is not an ASCII or UTF-8 encoded text file" in err[0]
    assert base_app.last_result is False


def test_run_script_with_python_file(base_app, request, monkeypatch) -> None:
    read_input_mock = mock.MagicMock(name="read_input", return_value="2")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "pyscript", "stop.py")
    _out, err = run_cmd(base_app, f"run_script {filename}")
    assert "appears to be a Python file" in err[0]
    assert base_app.last_result is False


def test_run_script_with_utf8_file(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "scripts", "utf8.txt")

    assert base_app._script_dir == []
    assert base_app._current_script_dir is None

    # Get output out the script
    script_out, script_err = run_cmd(base_app, f"run_script {filename}")
    assert base_app.last_result is True

    assert base_app._script_dir == []
    assert base_app._current_script_dir is None

    # Now run the commands manually and compare their output to script's
    with open(filename, encoding="utf-8") as file:
        script_commands = file.read().splitlines()

    manual_out = []
    manual_err = []
    for cmdline in script_commands:
        out, err = run_cmd(base_app, cmdline)
        manual_out.extend(out)
        manual_err.extend(err)

    assert script_out == manual_out
    assert script_err == manual_err


def test_run_script_skips_byte_order_mark(say_app, tmp_path) -> None:
    # Some Windows editors and PowerShell 5.1 start a UTF-8 file with a byte order mark.
    # It is not part of the first command.
    script = tmp_path / "script.txt"
    script.write_text("say Łukasz ✨\n", encoding="utf-8-sig")

    out, err = run_cmd(say_app, f'run_script "{script}"')

    assert err == []
    assert out == ["Łukasz ✨"]
    assert say_app.last_result is True


def test_scripts_add_to_history(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "scripts", "help.txt")
    command = f"run_script {filename}"

    # Add to history
    base_app.scripts_add_to_history = True
    base_app.history.clear()
    run_cmd(base_app, command)
    assert len(base_app.history) == 2
    assert base_app.history.get(1).raw == command
    assert base_app.history.get(2).raw == "help -v"

    # Do not add to history
    base_app.scripts_add_to_history = False
    base_app.history.clear()
    run_cmd(base_app, command)
    assert len(base_app.history) == 1
    assert base_app.history.get(1).raw == command


def test_run_script_nested_run_scripts(base_app, request) -> None:
    # Verify that running a script with nested run_script commands works correctly,
    # and runs the nested script commands in the correct order.
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "scripts", "nested.txt")

    # Run the top level script
    initial_run = "run_script " + filename
    run_cmd(base_app, initial_run)
    assert base_app.last_result is True

    # Check that the right commands were executed.
    expected = f"""
{initial_run}
_relative_run_script precmds.txt
set allow_style Always
help
shortcuts
_relative_run_script postcmds.txt
set allow_style Terminal"""
    out, _err = run_cmd(base_app, "history -s")
    assert out == normalize(expected)


def test_runcmds_plus_hooks(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    prefilepath = os.path.join(test_dir, "scripts", "precmds.txt")
    postfilepath = os.path.join(test_dir, "scripts", "postcmds.txt")

    base_app.runcmds_plus_hooks(["run_script " + prefilepath, "help", "shortcuts", "run_script " + postfilepath])
    expected = f"""
run_script {prefilepath}
set allow_style Always
help
shortcuts
run_script {postfilepath}
set allow_style Terminal"""

    out, _err = run_cmd(base_app, "history -s")
    assert out == normalize(expected)


def test_runcmds_plus_hooks_ctrl_c(base_app, capsys) -> None:
    """Test Ctrl-C while in runcmds_plus_hooks"""
    import types

    def do_keyboard_interrupt(self, _) -> NoReturn:
        raise KeyboardInterrupt("Interrupting this command")

    base_app.do_keyboard_interrupt = types.MethodType(do_keyboard_interrupt, base_app)

    # Default behavior is to not stop runcmds_plus_hooks() on Ctrl-C
    base_app.history.clear()
    base_app.runcmds_plus_hooks(["help", "keyboard_interrupt", "shortcuts"])
    _out, err = capsys.readouterr()
    assert not err
    assert len(base_app.history) == 3

    # Ctrl-C should stop runcmds_plus_hooks() in this case
    base_app.history.clear()
    base_app.runcmds_plus_hooks(["help", "keyboard_interrupt", "shortcuts"], stop_on_keyboard_interrupt=True)
    _out, err = capsys.readouterr()
    assert err.startswith("Interrupting this command")
    assert len(base_app.history) == 2


def test_relative_run_script(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "script.txt")

    assert base_app._script_dir == []
    assert base_app._current_script_dir is None

    # Get output out the script
    script_out, script_err = run_cmd(base_app, f"_relative_run_script {filename}")
    assert base_app.last_result is True

    assert base_app._script_dir == []
    assert base_app._current_script_dir is None

    # Now run the commands manually and compare their output to script's
    with open(filename, encoding="utf-8") as file:
        script_commands = file.read().splitlines()

    manual_out = []
    manual_err = []
    for cmdline in script_commands:
        out, err = run_cmd(base_app, cmdline)
        manual_out.extend(out)
        manual_err.extend(err)

    assert script_out == manual_out
    assert script_err == manual_err


@pytest.mark.parametrize("file_name", odd_file_names)
def test_relative_run_script_with_odd_file_names(base_app, file_name, monkeypatch) -> None:
    """Test file names with various patterns"""
    # Mock out the do_run_script call to see what args are passed to it
    run_script_mock = mock.MagicMock(name="do_run_script")
    monkeypatch.setattr("cmd2.Cmd.do_run_script", run_script_mock)

    run_cmd(base_app, f"_relative_run_script {su.quote(file_name)}")
    run_script_mock.assert_called_once_with(su.quote(file_name))


def test_relative_run_script_requires_an_argument(base_app) -> None:
    _out, err = run_cmd(base_app, "_relative_run_script")
    assert "Error: the following arguments" in err[1]
    assert base_app.last_result is None


def test_in_script(request) -> None:
    class HookApp(cmd2.Cmd):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.register_cmdfinalization_hook(self.hook)

        def hook(self: cmd2.Cmd, data: plugin.CommandFinalizationData) -> plugin.CommandFinalizationData:
            if self.in_script():
                self.poutput("WE ARE IN SCRIPT")
            return data

    hook_app = HookApp()
    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "script.txt")
    out, _err = run_cmd(hook_app, f"run_script {filename}")

    assert "WE ARE IN SCRIPT" in out[-1]


def test_system_exit_in_command(base_app, capsys) -> None:
    """Test raising SystemExit in a command"""
    import types

    exit_code = 5

    def do_system_exit(self, _) -> NoReturn:
        raise SystemExit(exit_code)

    base_app.do_system_exit = types.MethodType(do_system_exit, base_app)

    stop = base_app.onecmd_plus_hooks("system_exit")
    assert stop
    assert base_app.exit_code == exit_code


def test_passthrough_exception_in_command(base_app) -> None:
    """Test raising a PassThroughException in a command"""
    import types

    expected_err = "Pass me up"

    def do_passthrough(self, _) -> NoReturn:
        wrapped_ex = OSError(expected_err)
        raise exceptions.PassThroughException(wrapped_ex=wrapped_ex)

    base_app.do_passthrough = types.MethodType(do_passthrough, base_app)

    with pytest.raises(OSError, match=expected_err):
        base_app.onecmd_plus_hooks("passthrough")


class RedirectionApp(cmd2.Cmd):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

    def do_print_output(self, _: str) -> None:
        """Print output to sys.stdout and self.stdout."""

        # Only data written to self.stdout is redirected.
        # Therefore the print() call will not be.
        print("print")
        self.poutput("poutput")

    def do_print_feedback(self, _: str) -> None:
        """Call pfeedback."""
        self.pfeedback("feedback")


@pytest.fixture
def redirection_app() -> RedirectionApp:
    return RedirectionApp()


def test_output_redirection(redirection_app: RedirectionApp, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify that redirection captures data written to self.stdout and not sys.stdout."""
    fd, filename = tempfile.mkstemp(prefix="cmd2_test", suffix=".txt")
    os.close(fd)

    try:
        # Verify that writing to a file works
        run_cmd(redirection_app, f"print_output > {filename}")

        # Verify print() went to sys.stdout
        out, _err = capsys.readouterr()
        assert out == "print\n"

        with open(filename) as f:
            lines = f.read().splitlines()

        # Only data written to self.stdout should be in the file
        assert len(lines) == 1
        assert lines[0] == "poutput"

        # Verify that appending to a file also works
        run_cmd(redirection_app, f"print_output >> {filename}")

        out, _err = capsys.readouterr()
        assert out == "print\n"

        with open(filename) as f:
            lines = f.read().splitlines()

        assert len(lines) == 2
        assert lines[0] == "poutput"
        assert lines[1] == "poutput"
    finally:
        os.remove(filename)


def test_output_redirection_to_nonexistent_directory(redirection_app) -> None:
    filename = "~/fakedir/this_does_not_exist.txt"

    _out, err = run_cmd(redirection_app, f"print_output > {filename}")
    assert "Failed to redirect" in err[0]

    _out, err = run_cmd(redirection_app, f"print_output >> {filename}")
    assert "Failed to redirect" in err[0]


def test_output_redirection_to_too_long_filename(redirection_app) -> None:
    filename = (
        "~/sdkfhksdjfhkjdshfkjsdhfkjsdhfkjdshfkjdshfkjshdfkhdsfkjhewfuihewiufhweiufhiweufhiuewhiuewhfiuwehfia"
        "ewhfiuewhfiuewhfiuewhiuewhfiuewhfiuewfhiuwehewiufhewiuhfiweuhfiuwehfiuewfhiuwehiuewfhiuewhiewuhfiueh"
        "fiuwefhewiuhewiufhewiufhewiufhewiufhewiufhewiufhewiufhewiuhewiufhewiufhewiuheiufhiuewheiwufhewiufheu"
        "fheiufhieuwhfewiuhfeiufhiuewfhiuewheiwuhfiuewhfiuewhfeiuwfhewiufhiuewhiuewhfeiuwhfiuwehfuiwehfiuehie"
        "whfieuwfhieufhiuewhfeiuwfhiuefhueiwhfw"
    )

    _out, err = run_cmd(redirection_app, f"print_output > {filename}")
    assert "Failed to redirect" in err[0]

    _out, err = run_cmd(redirection_app, f"print_output >> {filename}")
    assert "Failed to redirect" in err[0]


def test_feedback(redirection_app) -> None:
    f, filename = tempfile.mkstemp(prefix="cmd2_test", suffix=".txt")
    os.close(f)

    try:
        run_cmd(redirection_app, f"print_feedback > {filename}")
        with open(filename) as f:
            content = f.read().splitlines()
        assert "feedback" in content
    finally:
        os.remove(filename)


def test_disallow_redirection(redirection_app: RedirectionApp, capsys: pytest.CaptureFixture[str]) -> None:
    # Set allow_redirection to False
    redirection_app.allow_redirection = False

    filename = "test_allow_redirect.txt"

    # Verify output wasn't redirected
    out, _err = run_cmd(redirection_app, f"print_output > {filename}")
    assert "poutput" in out

    # Verify that no file was created
    assert not os.path.exists(filename)


def test_pipe_to_shell(redirection_app: RedirectionApp, capsys: pytest.CaptureFixture[str], running_pipe_process) -> None:
    out, err = run_cmd(redirection_app, "print_output | sort")

    # Verify print() went to sys.stdout
    captured = capsys.readouterr()
    assert captured.out == "print\n"

    # Verify only data written to self.stdout was piped
    assert "print" not in out
    assert "poutput" in out
    assert not err


def test_pipe_to_shell_and_redirect(redirection_app, running_pipe_process) -> None:
    filename = "out.txt"
    out, err = run_cmd(redirection_app, f"print_output | sort > {filename}")
    assert not out
    assert not err
    assert os.path.exists(filename)
    os.remove(filename)


class BrokenPipeApp(cmd2.Cmd):
    """Commands which hit a broken pipe without going through one of cmd2's print methods."""

    def do_own_console(self, _: str) -> None:
        """Print through a console of its own, for longer than the reader of its output stays around."""
        console = ru.Cmd2GeneralConsole(file=self.stdout)

        # More than fits in a pipe, so the command is still writing when the reader goes away
        for _line in range(4096):
            console.print("x" * 1024)
        self.perror("the pipe never broke")

    def do_raise_broken_pipe(self, _: str) -> None:
        """Raise the error a write to a closed pipe or socket raises."""
        raise BrokenPipeError

    def do_other_console(self, _: str) -> None:
        """Print through a console which writes somewhere other than the command's output."""
        ru.Cmd2GeneralConsole(file=self.other_stream).print("x")

    def do_unwind(self, how: str) -> None:
        """Have a console write as an exception ends the command, as the with block of a progress display does."""
        try:
            raise KeyboardInterrupt if how == "interrupt" else SystemExit(5)
        finally:
            ru.Cmd2GeneralConsole(file=self.stdout).print("x")

    def do_quiet(self, _: str) -> None:
        """Write nothing."""

    def console_hook(self, data: cmd2.plugin.CommandFinalizationData) -> cmd2.plugin.CommandFinalizationData:
        """Print through a console of its own once a command has finished."""
        ru.Cmd2GeneralConsole(file=self.stdout).print("x")
        return data


@pytest.fixture
def broken_pipe() -> Iterator[TextIO]:
    """A stream which writes to a pipe nothing reads."""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    stream = open(write_fd, "w")  # noqa: SIM115
    yield stream

    # Closing flushes what a failed write left in the buffer, which fails again
    with contextlib.suppress(BrokenPipeError):
        stream.close()


#: A closed pipe raises BrokenPipeError on POSIX. On Windows it can raise another OSError, which no part of cmd2 handles.
posix_broken_pipe = pytest.mark.skipif(sys.platform == "win32", reason="a write to a closed pipe raises another OSError")


@posix_broken_pipe
def test_broken_pipe_from_a_commands_own_console_is_ignored(broken_pipe, capsys) -> None:
    """Whatever stdout is a pipe to, a command ends quietly when its reader goes away, as one which uses poutput() does."""
    app = BrokenPipeApp(stdout=broken_pipe)
    app.onecmd_plus_hooks("own_console")
    assert not capsys.readouterr().err


@posix_broken_pipe
def test_broken_pipe_from_a_commands_own_console_prints_the_warning(broken_pipe, capsys) -> None:
    app = BrokenPipeApp(stdout=broken_pipe)
    app.broken_pipe_warning = "The pipe broke"
    app.onecmd_plus_hooks("own_console")
    assert capsys.readouterr().err == "The pipe broke\n"


@posix_broken_pipe
def test_broken_pipe_from_a_piped_commands_own_console_is_ignored(running_pipe_process) -> None:
    """The shell command a command's output is piped to exits before reading all of it.

    head cannot exit before the command has written a line, so cmd2 never finds that the pipe process ended before the
    command could run, however slowly the two start.
    """
    out, err = run_cmd(BrokenPipeApp(), "own_console | head -n 1")
    assert out == ["x" * 1024]
    assert not err


@posix_broken_pipe
def test_broken_pipe_from_the_console_of_a_command_in_a_piped_script_is_ignored(tmp_path, running_pipe_process) -> None:
    script = tmp_path / "script.txt"
    script.write_text("own_console\n")
    out, err = run_cmd(BrokenPipeApp(), f"run_script {script} | head -n 1")
    assert out == ["x" * 1024]
    assert not err


@posix_broken_pipe
def test_broken_pipe_from_a_console_on_another_stream_is_reported(broken_pipe) -> None:
    """A console knows which stream broke. Only the command's output going away is expected."""
    app = BrokenPipeApp()
    app.other_stream = broken_pipe
    _out, err = run_cmd(app, "other_console")
    assert any("BrokenPipeError" in line for line in err)


@posix_broken_pipe
def test_broken_pipe_does_not_hide_the_interrupt_it_replaced(broken_pipe) -> None:
    """Ctrl-C still stops a script when a console hits a broken pipe as the interrupt ends the command."""
    app = BrokenPipeApp(stdout=broken_pipe)
    with pytest.raises(KeyboardInterrupt):
        app.onecmd_plus_hooks("unwind interrupt", raise_keyboard_interrupt=True)


@posix_broken_pipe
def test_broken_pipe_does_not_hide_the_exit_it_replaced(broken_pipe) -> None:
    app = BrokenPipeApp(stdout=broken_pipe)
    assert app.onecmd_plus_hooks("unwind exit") is True
    assert app.exit_code == 5


@posix_broken_pipe
def test_broken_pipe_from_the_console_of_a_finalization_hook_is_ignored(broken_pipe, capsys) -> None:
    app = BrokenPipeApp(stdout=broken_pipe)
    app.register_cmdfinalization_hook(app.console_hook)
    app.onecmd_plus_hooks("quiet")
    assert not capsys.readouterr().err


@pytest.mark.parametrize("redirection", ["", " | sort", " > {file}"])
def test_broken_pipe_raised_by_a_command_is_reported(tmp_path, running_pipe_process, redirection) -> None:
    """Only a console knows that it was the command's output which broke. Any other BrokenPipeError is not hidden."""
    app = BrokenPipeApp()
    app.broken_pipe_warning = "The pipe broke"
    _out, err = run_cmd(app, "raise_broken_pipe" + redirection.format(file=tmp_path / "out.txt"))
    assert "BrokenPipeError" in err[0]
    assert "The pipe broke" not in err


@pytest.mark.parametrize(
    "terminal",
    [False, pytest.param(True, marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control"))],
)
def test_pipe_to_shell_error(redirection_app, mocker, capsys, terminal) -> None:
    """An already-exited pipe process must be reported before the command runs.

    A real nonexistent command may take longer than the startup probe under load.
    In that case the command runs and writes to a closing pipe instead, exercising
    a different path (including EINVAL on Windows). Model the early exit explicitly.
    """
    popen = mocker.patch("subprocess.Popen", autospec=True)
    process = popen.return_value
    process.returncode = 127
    process.wait.return_value = 127
    reader = mocker.patch("cmd2.utils.ProcReader").return_value
    if terminal:
        terminal_stream = mocker.Mock()
        terminal_stream.isatty.return_value = True
        terminal_stream.fileno.return_value = 10
        redirection_app.stdout = terminal_stream
        mocker.patch("os.tcgetpgrp", return_value=os.getpgrp())
        mocker.patch("os.getsid", return_value=os.getpgrp())
        sigmask = mocker.patch("signal.pthread_sigmask", return_value=set())
        previous_tstp = signal.getsignal(signal.SIGTSTP)

        def start_pipe(*args, **kwargs):
            # Session-led pipelines inherit ignored Ctrl-Z, but the caller's handler must be restored even when startup reports
            # an early exit.
            assert signal.getsignal(signal.SIGTSTP) == signal.SIG_IGN
            return process

        popen.side_effect = start_pipe

    if terminal:
        # run_cmd captures stderr in a StdSim, which deliberately disables terminal handoff.
        redirection_app.onecmd_plus_hooks("print_output | foobarbaz.this_does_not_exist")
        out, error_text = capsys.readouterr()
        err = error_text.splitlines()
    else:
        out, err = run_cmd(redirection_app, "print_output | foobarbaz.this_does_not_exist")
    assert not out
    assert "Pipe process exited with code 127 before command could run" in " ".join(err)
    assert capsys.readouterr().out == ""
    # The pipe process is reaped, and what it wrote to a pipe passed on.
    reader.wait.assert_called_once_with()
    if terminal:
        assert signal.getsignal(signal.SIGTSTP) == previous_tstp
        reader._wait_for_exit.assert_called_once_with(0.2)
        process.wait.assert_not_called()
        # SIGTTOU is blocked only inside ProcReader's lends. Blocking it for the whole pipeline would leak the mask into every
        # child the command starts.
        sigmask.assert_not_called()
    else:
        process.wait.assert_called_once()
    assert popen.call_args.kwargs["stdin"].closed


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("returncode", [-signal.SIGINT, 128 + signal.SIGINT])
def test_ctrl_c_while_a_pipe_process_starts_stops_a_script(redirection_app, mocker, capsys, returncode) -> None:
    """The pipeline has the terminal, so Ctrl-C ends it and not cmd2. That is no failure of the pipe process."""
    mocker.patch("subprocess.Popen", autospec=True).return_value.returncode = returncode
    reader = mocker.patch("cmd2.utils.ProcReader").return_value
    terminal = io.StringIO()
    mocker.patch.object(terminal, "isatty", return_value=True)
    mocker.patch.object(terminal, "fileno", return_value=10)
    redirection_app.stdout = terminal
    mocker.patch("os.tcgetpgrp", return_value=os.getpgrp())
    mocker.patch("os.getsid", return_value=os.getpgrp())

    redirection_app.runcmds_plus_hooks(["print_output | cat", "print_output"], stop_on_keyboard_interrupt=True)

    # The line of the ^C is ended, and neither command runs.
    assert terminal.getvalue() == "\n"
    assert capsys.readouterr().err.splitlines() == ["Got a keyboard interrupt"]
    reader.wait.assert_called_once_with()


def test_pipe_to_shell_error_keeps_what_the_pipe_process_wrote(redirection_app, mocker) -> None:
    """A pipe process that exits before the command runs may say why, as a shell does for a command it cannot find.

    With its output captured, as in a pyscript, that must reach the captured stderr too.
    """
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        # Exit before the startup check, however loaded the system is
        process.wait()
        return process

    mocker.patch("subprocess.Popen", popen)
    out, err = run_cmd(redirection_app, "print_output | echo pipe output && cmd2_test_no_such_command")
    assert out == ["pipe output"]
    assert "cmd2_test_no_such_command" in " ".join(err)
    assert "before command could run" in err[-1]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("android", [False, True])
def test_terminal_pipe_start_gate_uses_the_platform_shell(redirection_app, mocker, monkeypatch, android) -> None:
    """The start gate runs in the POSIX shell Popen() itself would use: Android has no /bin/sh."""
    if android:
        monkeypatch.setattr(sys, "getandroidapilevel", lambda: 30, raising=False)
    else:
        monkeypatch.delattr(sys, "getandroidapilevel", raising=False)
    monkeypatch.delenv("SHELL", raising=False)
    popen = mocker.patch("subprocess.Popen", autospec=True)
    popen.return_value.returncode = 127
    terminal_stream = mocker.Mock()
    terminal_stream.isatty.return_value = True
    terminal_stream.fileno.return_value = 10
    redirection_app.stdout = terminal_stream
    mocker.patch("os.tcgetpgrp", return_value=os.getpgrp())
    mocker.patch("cmd2.utils.ProcReader")
    redirection_app.onecmd_plus_hooks("print_output | less")
    shell = "/system/bin/sh" if android else "/bin/sh"
    assert popen.call_args.kwargs["executable"] == shell
    # With SHELL unset, the gate hands the command to that shell, too.
    assert f"exec {shell} -c less" in popen.call_args.args[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("stdout", ["pipeline", "file"])
def test_shell_joins_only_the_pipeline_it_writes_to(base_app, tmp_path, stdout) -> None:
    """A shell command joins the pipeline's job only when its output goes to that pipeline.

    Then it writes to the consumer's pipe itself: it holds the terminal lent for as long as it
    runs, so it needs no relay. A command whose output goes elsewhere, such as a file a
    command redirected self.stdout to, has no reason to share the consumer's terminal.
    """
    leader = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], process_group=0)
    spawned = []
    spawned_in_suspension = []
    suspension = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        spawned.append(kwargs)
        spawned_in_suspension.append(bool(suspension))
        return real_popen(*args, **kwargs)

    @contextlib.contextmanager
    def _suspension():
        suspension.append(True)
        try:
            yield
        finally:
            suspension.pop()

    pipeline = mock.Mock(_terminal_group=leader.pid, _lend_terminal=contextlib.nullcontext, _suspension=_suspension)
    base_app._cur_pipe_proc_reader = pipeline
    try:
        if stdout == "pipeline":
            base_app.stdout, read_fd = pipeline_stdout(pipeline)
            writer = base_app.stdout.buffer.raw
            # As a session leader, cmd2 ignores SIGTSTP to spawn the command. A stop relayed meanwhile would be lost, so the
            # spawn holds off relays.
            with mock.patch("subprocess.Popen", popen), mock.patch("os.getsid", return_value=os.getpgrp()):
                base_app.do_shell("echo joined")
            assert spawned_in_suspension == [True]
            assert spawned[0]["process_group"] == leader.pid
            assert isinstance(spawned[0]["stdout"], int)
            assert writer._relay is None
            base_app.stdout.close()
            assert read_all(read_fd) == b"joined\n"
        else:
            with (tmp_path / "output").open("w+") as output, mock.patch("subprocess.Popen", popen):
                base_app.stdout = output
                base_app.do_shell("echo elsewhere")
                output.seek(0)
                assert output.read() == "elsewhere\n"
            assert "process_group" not in spawned[0]
        assert base_app.last_result == 0
    finally:
        leader.kill()
        leader.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_shell_from_a_worker_thread_stays_out_of_the_pipeline(base_app, tmp_path) -> None:
    """Joining a pipeline's job means relaying stops to the main thread, and may change signal handlers.

    Only the main thread may do that, so a shell command run from another thread does not join.
    """
    lent = []

    @contextlib.contextmanager
    def _lend_terminal():
        lent.append(True)
        yield

    spawned = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        spawned.append(kwargs)
        return real_popen(*args, **kwargs)

    pipeline = mock.Mock(_terminal_group=os.getpgrp(), _lend_terminal=_lend_terminal)
    base_app._cur_pipe_proc_reader = pipeline
    base_app.stdout, read_fd = pipeline_stdout(pipeline)
    with mock.patch("subprocess.Popen", popen):
        worker = threading.Thread(target=base_app.do_shell, args=("echo worker",))
        worker.start()
        worker.join(10)
    base_app.stdout.close()
    assert read_all(read_fd) == b"worker\n"
    assert "process_group" not in spawned[0]
    assert not lent


@contextlib.contextmanager
def recording_cmd2_opens():
    """Record the files cmd2.cmd2 opens, such as the ends of a pipe.

    Holding them keeps garbage collection from closing them, and whether they are closed does not
    depend on which descriptors other threads open meanwhile.
    """
    opened = []

    def recording_open(*args, **kwargs):
        file = open(*args, **kwargs)  # noqa: SIM115
        opened.append(file)
        return file

    with mock.patch("cmd2.cmd2.open", recording_open, create=True):
        yield opened


def test_redirect_output_closes_the_pipe_when_the_spawn_fails(base_app) -> None:
    """A pipe process that cannot be started, such as for want of processes, must not leave the pipe open."""
    import errno

    statement = base_app.statement_parser.parse("help | less")
    base_app.stdout = cmd2.utils.StdSim(io.StringIO())
    with (
        recording_cmd2_opens() as opened,
        mock.patch("subprocess.Popen", side_effect=OSError(errno.EAGAIN, "Resource temporarily unavailable")),
        pytest.raises(OSError, match="Resource temporarily unavailable"),
    ):
        base_app._redirect_output(statement)

    assert len(opened) == 2
    assert all(file.closed for file in opened)


def test_redirect_output_leaves_no_pipe_open_for_a_closed_stdout(base_app, tmp_path) -> None:
    """Checking where the pipe's output goes fails for a stdout that is closed. No pipe may stay open then either."""
    statement = base_app.statement_parser.parse("help | less")
    with (tmp_path / "output").open("w") as closed_stdout:
        pass
    base_app.stdout = closed_stdout
    with recording_cmd2_opens() as opened, pytest.raises(ValueError, match="closed file"):
        base_app._redirect_output(statement)

    assert all(file.closed for file in opened)


def test_restore_output_resets_pipe_state_when_the_wait_fails(base_app) -> None:
    """A failed handback while waiting for the pipe process must not leave it current.

    Otherwise ppaged() would never page again, and Ctrl-C would keep going to a dead group.
    """
    import errno

    statement = base_app.statement_parser.parse("help | less")
    saved_stdout = base_app.stdout
    saved = cmd2.utils.RedirectionSavedState(saved_stdout, None, False)
    saved.redirecting = True
    reader = mock.Mock(_lend_terminal=contextlib.nullcontext)
    reader.wait.side_effect = OSError(errno.EIO, "terminal hung up")
    base_app._cur_pipe_proc_reader = reader
    base_app._redirecting = True
    base_app.stdout = io.StringIO()

    with pytest.raises(OSError, match="terminal hung up"):
        base_app._restore_output(statement, saved)

    assert base_app.stdout is saved_stdout
    assert base_app._cur_pipe_proc_reader is None
    assert base_app._redirecting is False


def test_restore_output_lends_the_terminal_before_the_consumer_reads_eof(base_app) -> None:
    """A consumer may set its terminal modes once it reads EOF, as `vim -` does after reading its input.

    From the background, that stops it with SIGTTOU, and on macOS the call then fails with
    EINTR as it is continued. So the pipeline has the terminal before its pipe closes.
    """
    import contextlib

    statement = base_app.statement_parser.parse("help | vim -")
    saved = cmd2.utils.RedirectionSavedState(base_app.stdout, None, False)
    saved.redirecting = True
    lent = []
    events = []

    @contextlib.contextmanager
    def lend_terminal():
        lent.append(True)
        try:
            yield
        finally:
            lent.pop()

    reader = mock.Mock(_lend_terminal=lend_terminal)
    reader.wait.side_effect = lambda: events.append(("wait", bool(lent)))
    redirected = mock.Mock()
    redirected.close.side_effect = lambda: events.append(("close", bool(lent)))
    base_app._cur_pipe_proc_reader = reader
    base_app._redirecting = True
    base_app.stdout = redirected

    base_app._restore_output(statement, saved)

    assert events == [("close", True), ("wait", True)]
    assert not lent


@pytest.mark.parametrize("failure", ["clipboard", "close"])
def test_restore_output_restores_stdout_when_ending_the_redirection_fails(base_app, mocker, failure) -> None:
    """A failed clipboard write, or a pipe that fails to close, must not leave stdout redirected.

    Every later command's output would go to the temporary file, or fail on the closed pipe.
    """
    import errno

    statement = base_app.statement_parser.parse("help >" if failure == "clipboard" else "help | less")
    saved_stdout = base_app.stdout
    saved = cmd2.utils.RedirectionSavedState(saved_stdout, None, False)
    saved.redirecting = True
    redirected = mock.MagicMock()
    if failure == "clipboard":
        redirected.read.return_value = "help text"
        mocker.patch("cmd2.cmd2.write_to_paste_buffer", side_effect=RuntimeError("no clipboard"))
    else:
        redirected.close.side_effect = OSError(errno.EIO, "terminal hung up")
    base_app._redirecting = True
    base_app.stdout = redirected

    with pytest.raises((RuntimeError, OSError)):
        base_app._restore_output(statement, saved)

    assert base_app.stdout is saved_stdout
    # The temporary file is closed even though its contents never reached the clipboard.
    redirected.close.assert_called_once_with()
    assert base_app._redirecting is False


class QuietApp(cmd2.Cmd):
    """An app with a command which does nothing, for tests of what happens around a command."""

    def do_quiet(self, _: cmd2.Statement) -> None:
        """Do nothing."""


@pytest.mark.parametrize("handler", ["cmd2", "python"])
@pytest.mark.parametrize(
    "flow", ["redirection", "clipboard", "pipe", "PyBridge", "PyBridge with a redirection", "text script", "Python script"]
)
def test_ctrl_c_after_a_command_leaves_nothing_changed(flow, handler, tmp_path, monkeypatch, capsys) -> None:
    """What a command changes for as long as it runs is put back wherever a Ctrl-C arrives after it.

    One can arrive before there is signal protection to hold it off. The output of every later command then went to the
    file or into the capture, or each later Python script was refused as a recursive one.
    """
    app = QuietApp(allow_cli_args=False)
    script = tmp_path / ("script.py" if flow == "Python script" else "script.txt")
    script.write_text("app('quiet')" if flow == "Python script" else "quiet")
    monkeypatch.setattr(cmd2.cmd2, "get_paste_buffer", lambda: "")
    monkeypatch.setattr(cmd2.cmd2, "write_to_paste_buffer", lambda _: None)
    pipes = []

    if flow == "pipe":
        set_up = app._setup_redirection
        reader: Any = SimpleNamespace(_lend_terminal=contextlib.nullcontext, wait=lambda: None, send_sigint=lambda: None)

        def set_up_pipe(statement: cmd2.Statement) -> utils.RedirectionSavedState:
            """Redirect to a file, with what a pipe process adds to that."""
            saved = set_up(statement)
            pipes.append("open")
            saved.pipe_context = contextlib.ExitStack()
            saved.pipe_context.callback(pipes.pop)
            app._cur_pipe_proc_reader = reader
            return saved

        monkeypatch.setattr(app, "_setup_redirection", set_up_pipe)

    def run() -> None:
        if flow.startswith("PyBridge"):
            PyBridge(app)(f"quiet > {os.devnull}" if "redirection" in flow else "quiet")
        elif flow.endswith("script"):
            app.onecmd_plus_hooks(f"{'run_pyscript' if flow == 'Python script' else 'run_script'} {script}")
        else:
            app.onecmd_plus_hooks("quiet >" if flow == "clipboard" else f"quiet > {os.devnull}")

    def state() -> dict[str, Any]:
        return {
            "stdout": app.stdout,
            "stderr": sys.stderr,
            "redirecting": app._redirecting,
            "pipe": (app._cur_pipe_proc_reader, list(pipes)),
            "scripts": (app._in_py, list(sys.path), list(app._script_dir)),
            "Ctrl-C": (bool(app.sigint_protection), signal.getsignal(signal.SIGINT)),
        }

    # What follows the command within a script is the same as without one
    after = {"text script": "runcmds_plus_hooks", "Python script": "runcode"}.get(flow, "do_quiet")
    original = signal.signal(signal.SIGINT, app.sigint_handler if handler == "cmd2" else signal.default_int_handler)
    try:
        run()
        before = state()
        total = interrupt_at(None, run, after=after)
        assert total > 50
        for point in range(1, total + 1):
            with contextlib.suppress(KeyboardInterrupt):
                interrupt_at(point, run, after=after)
            assert (point, state()) == (point, before)
    finally:
        signal.signal(signal.SIGINT, original)


@pytest.mark.parametrize("handler", ["cmd2", "python"])
def test_ctrl_c_while_a_pipe_process_is_waited_for(handler, monkeypatch) -> None:
    """Python's handler ends the wait for a pipe process, which can take long. cmd2's passes the Ctrl-C on to the process."""
    app = QuietApp(allow_cli_args=False)
    output = app.stdout
    waits = []
    reader = mock.Mock(_lend_terminal=contextlib.nullcontext)

    def wait() -> None:
        waits.append("began")
        signal.raise_signal(signal.SIGINT)
        waits.append("ended")

    reader.wait = wait
    monkeypatch.setattr(app, "do_quiet", lambda _: setattr(app, "_cur_pipe_proc_reader", reader))
    original = signal.signal(signal.SIGINT, app.sigint_handler if handler == "cmd2" else signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt) if handler == "python" else contextlib.nullcontext():
            app.onecmd_plus_hooks(f"quiet > {os.devnull}", raise_keyboard_interrupt=True)
        assert waits == (["began"] if handler == "python" else ["began", "ended"])
        assert reader.send_sigint.call_count == (handler == "cmd2")
        assert (app.stdout, app._cur_pipe_proc_reader, app._redirecting) == (output, None, False)
        assert not app.sigint_protection
    finally:
        signal.signal(signal.SIGINT, original)


def test_wait_is_interruptible_only_in_its_own_protected_work(base_app) -> None:
    """A wait within other protected work leaves that uninterrupted, and one without any leaves the handler alone."""
    protection = base_app._display_protection
    happened = []
    original = signal.signal(signal.SIGINT, lambda *_: happened.append("Ctrl-C"))
    handler = signal.getsignal(signal.SIGINT)
    try:
        with protection.interruptible():
            pass
        assert signal.getsignal(signal.SIGINT) is handler

        with protection:
            with protection, protection.interruptible():
                signal.raise_signal(signal.SIGINT)
                happened.append("inner wait ends")
            with protection.interruptible():
                happened.append("outer wait begins")
            happened.append("work ends")
        assert happened == ["inner wait ends", "Ctrl-C", "outer wait begins", "work ends"]
        assert signal.getsignal(signal.SIGINT) is handler
    finally:
        signal.signal(signal.SIGINT, original)


def test_pipe_process_of_another_thread_is_waited_for_under_signal_protection(monkeypatch) -> None:
    """Ctrl-C is for the pipe process then, whichever thread waits for it."""
    app = QuietApp(allow_cli_args=False)
    protected = []
    reader = SimpleNamespace(_lend_terminal=contextlib.nullcontext, wait=lambda: protected.append(bool(app.sigint_protection)))
    monkeypatch.setattr(app, "do_quiet", lambda _: setattr(app, "_cur_pipe_proc_reader", reader))
    with ThreadPoolExecutor() as executor:
        executor.submit(app.onecmd_plus_hooks, f"quiet > {os.devnull}").result()
    assert protected == [True]
    assert not app.sigint_protection


def test_pybridge_does_not_keep_the_output_of_finalization_hooks() -> None:
    """What a PyBridge call returns is the output of the command, and not that of the hooks which run after it."""
    app = RedirectionApp(allow_cli_args=False)

    def hook(data: plugin.CommandFinalizationData) -> plugin.CommandFinalizationData:
        app.poutput("from the hook")
        return data

    app.register_cmdfinalization_hook(hook)
    assert PyBridge(app)("print_output").stdout == "poutput\n"


def test_send_to_paste_buffer(redirection_app: RedirectionApp, capsys: pytest.CaptureFixture[str], mocker) -> None:
    # Exercise cmd2's real clipboard redirection against a private backend, not the
    # shared OS clipboard (which another test run or desktop application can alter).
    contents = "previous clipboard contents\n"

    def copy(text: str) -> None:
        nonlocal contents
        contents = text

    mocker.patch("pyperclip.copy", autospec=True, side_effect=copy)
    mocker.patch("pyperclip.paste", autospec=True, side_effect=lambda: contents)

    # Test writing to the PasteBuffer/Clipboard
    run_cmd(redirection_app, "print_output >")

    # Verify print() went to sys.stdout
    out, _err = capsys.readouterr()
    assert out == "print\n"

    lines = cmd2.clipboard.get_paste_buffer().splitlines()
    assert len(lines) == 1
    assert lines[0] == "poutput"

    # Test appending to the PasteBuffer/Clipboard
    run_cmd(redirection_app, "print_output >>")

    out, _err = capsys.readouterr()
    assert out == "print\n"

    lines = cmd2.clipboard.get_paste_buffer().splitlines()
    assert len(lines) == 2
    assert lines[0] == "poutput"
    assert lines[1] == "poutput"


def test_get_paste_buffer_exception(redirection_app, mocker, capsys) -> None:
    # Force get_paste_buffer to throw an exception
    pastemock = mocker.patch("pyperclip.paste")
    pastemock.side_effect = ValueError("foo")

    # Redirect command output to the clipboard
    redirection_app.onecmd_plus_hooks("print_output > ")

    # Make sure we got the exception output
    out, err = capsys.readouterr()
    assert out == ""
    # this just checks that cmd2 is surfacing whatever error gets raised by pyperclip.paste
    assert "ValueError" in err
    assert "foo" in err


def test_append_to_paste_buffer_keeps_any_text(redirection_app, monkeypatch, capsys, non_utf8_locale) -> None:
    """What the clipboard holds is kept whichever encoding the locale has, as on Windows."""
    written = []
    monkeypatch.setattr(cmd2.cmd2, "get_paste_buffer", lambda: "漢字\n")
    monkeypatch.setattr(cmd2.cmd2, "write_to_paste_buffer", written.append)

    redirection_app.onecmd_plus_hooks("print_output >>")

    assert written == ["漢字\npoutput\n"]
    assert capsys.readouterr().err == ""


def test_append_to_paste_buffer_which_fails_does_not_keep_stdout(redirection_app, monkeypatch, capsys) -> None:
    """The output of later commands is not sent to a temporary file once the clipboard's text could not be written to one."""
    output = redirection_app.stdout = io.StringIO()
    monkeypatch.setattr(cmd2.cmd2, "get_paste_buffer", lambda: "half of a pair: \ud83d")

    redirection_app.onecmd_plus_hooks("print_output >>")

    assert "UnicodeEncodeError" in capsys.readouterr().err
    assert redirection_app.stdout is output
    redirection_app.onecmd_plus_hooks("print_output")
    assert output.getvalue() == "poutput\n"


def test_allow_clipboard_initializer(redirection_app) -> None:
    assert redirection_app.allow_clipboard is True
    noclipcmd = cmd2.Cmd(allow_clipboard=False)
    assert noclipcmd.allow_clipboard is False


# Disallowing clipboard access must be checked before contacting the backend.
def test_allow_clipboard(base_app) -> None:
    base_app.allow_clipboard = False
    out, err = run_cmd(base_app, "help >")
    assert not out
    assert "Clipboard access not allowed" in err


def test_base_timing(base_app, monkeypatch) -> None:
    """The time a command took is the time on the clock after it, less the time on the clock before it.

    The clock is not the real one. How long a command takes is up to the machine which runs it: one
    which takes a fraction of a millisecond can be held up for a fifth of a second where the
    processors are busy, and takes no time at all by a clock which ticks as seldom as Windows's.
    """
    start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    step = dt.timedelta(minutes=2, seconds=3, microseconds=450000)
    readings = itertools.count()

    class Clock(dt.datetime):
        """A clock which is later by the same step each time it is read."""

        @classmethod
        def now(cls, tz=None):
            assert tz is dt.timezone.utc
            return start + next(readings) * step

    monkeypatch.setattr(cmd2.cmd2, "dt", SimpleNamespace(datetime=Clock, timezone=dt.timezone))
    out, err = run_cmd(base_app, "set timing True")
    assert out[0].startswith("timing")
    assert out[0].endswith("─> True")
    assert err == ["Elapsed: 0:02:03.450000"]

    # A command is timed for as long as the setting is on, and not once it is off.
    _, err = run_cmd(base_app, "help -v")
    assert err == ["Elapsed: 0:02:03.450000"]
    _, err = run_cmd(base_app, "set timing False")
    assert err == []
    _, err = run_cmd(base_app, "help -v")
    assert err == []


def test_base_debug(base_app) -> None:
    # Verify the debug toggle and real traceback, without syntax-highlighting the
    # entire cmd2 source file just to assert the traceback header.
    base_app.traceback_kwargs["suppress"] = [cmd2]
    # Purposely set the editor to None
    base_app.editor = None

    # Make sure we get an exception, but cmd2 handles it
    out, err = run_cmd(base_app, "edit")
    assert "ValueError: Please use 'set editor'" in err[0]
    assert "To enable full traceback" in err[3]

    # Set debug true
    out, err = run_cmd(base_app, "set debug True")
    assert not err
    assert out[0].startswith("debug")
    assert out[0].endswith("─> True")

    # Verify that we now see the exception traceback
    out, err = run_cmd(base_app, "edit")
    assert "Traceback (most recent call last)" in err[0]


def test_debug_not_settable(base_app) -> None:
    # Set debug to False and make it unsettable
    base_app.debug = False
    base_app.remove_settable("debug")

    # Cause an exception by setting editor to None and running edit
    base_app.editor = None
    _out, err = run_cmd(base_app, "edit")

    # Since debug is unsettable, the user will not be given the option to enable a full traceback
    assert err == ["ValueError: Please use 'set editor' to specify your text editing program of", "choice."]


def test_blank_exception(mocker, base_app):
    mocker.patch("cmd2.Cmd.do_help", side_effect=Exception)
    _out, err = run_cmd(base_app, "help")

    # When an exception has no message, the first error line is just its type.
    assert err[0] == "Exception"


def test_remove_settable_keyerror(base_app) -> None:
    with pytest.raises(KeyError):
        base_app.remove_settable("fake")


def test_edit_file(base_app, request, monkeypatch) -> None:
    # Set a fake editor just to make sure we have one.  We aren't really going to call it due to the mock
    base_app.editor = "fooedit"

    # Mock out the subprocess.Popen call so we don't actually open an editor
    m = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", m)

    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "script.txt")

    run_cmd(base_app, f"edit {filename}")

    # We think we have an editor, so should expect a Popen call
    m.assert_called_once()


@pytest.mark.parametrize("file_name", odd_file_names)
def test_edit_file_with_odd_file_names(base_app, file_name, monkeypatch) -> None:
    """Test editor and file names with various patterns"""
    # Mock out the shell call to see what command line is passed to it
    shell_mock = mock.MagicMock(name="_run_shell_command")
    monkeypatch.setattr("cmd2.Cmd._run_shell_command", shell_mock)

    base_app.editor = "fooedit"
    run_cmd(base_app, f"edit {su.quote(file_name)}")

    if sys.platform.startswith("win") and '"' in file_name:
        # A double quote can't be passed to cmd.exe
        shell_mock.assert_not_called()
    else:
        shell_mock.assert_called_once_with(f"{utils._quote_shell_arg('fooedit')} {utils._quote_shell_arg(file_name)}")


def test_edit_file_with_spaces(base_app, request, monkeypatch) -> None:
    # Set a fake editor just to make sure we have one.  We aren't really going to call it due to the mock
    base_app.editor = "fooedit"

    # Mock out the subprocess.Popen call so we don't actually open an editor
    m = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", m)

    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "my commands.txt")

    run_cmd(base_app, f'edit "{filename}"')

    # We think we have an editor, so should expect a Popen call
    m.assert_called_once()


def test_edit_blank(base_app, monkeypatch) -> None:
    # Set a fake editor just to make sure we have one.  We aren't really going to call it due to the mock
    base_app.editor = "fooedit"

    # Mock out the subprocess.Popen call so we don't actually open an editor
    m = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", m)

    run_cmd(base_app, "edit")

    # We have an editor, so should expect a Popen call
    m.assert_called_once()


@pytest.fixture(scope="module")
def recording_editor_program(tmp_path_factory):
    """Return a program that records its argument. The tests share it, since macOS checks a new program as it first runs."""
    editor = tmp_path_factory.mktemp("editor") / "fake editor"
    editor.write_text('#!/bin/sh\nprintf \'%s\' "$1" > "$RECEIVED"\n')
    editor.chmod(0o755)
    return editor


@pytest.fixture
def recording_editor(base_app, recording_editor_program, tmp_path, monkeypatch):
    """Make the editor a real program that records the file name it is given, and run from an empty directory."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    received = tmp_path / "received.txt"
    monkeypatch.setenv("RECEIVED", str(received))
    base_app.editor = str(recording_editor_program)
    return received, work_dir


@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a POSIX shell script as the editor")
@pytest.mark.parametrize(
    "file_name",
    [
        "$(touch pwned).txt",
        "`touch pwned`.txt",
        "${HOME}.txt",
        "a; touch pwned; b.txt",
        "a > pwned | touch pwned.txt",
        'it\'s "quoted".txt',
        "two  spaces.txt",
        "back\\slash.txt",
        "-leading-dash.txt",
    ],
)
def test_run_editor_passes_file_name_literally(base_app, recording_editor, file_name) -> None:
    """The shell must not interpret anything in a file name: the editor gets it exactly, and nothing else runs."""
    received, work_dir = recording_editor

    base_app.run_editor(file_name)

    assert received.read_text() == file_name
    assert list(work_dir.iterdir()) == []


@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a POSIX shell script as the editor")
@pytest.mark.parametrize("file_name", ["$(touch pwned).txt", "`touch pwned`.txt"])
def test_edit_command_passes_file_name_literally(base_app, recording_editor, file_name) -> None:
    received, work_dir = recording_editor

    run_cmd(base_app, f"edit '{file_name}'")

    assert received.read_text() == file_name
    assert list(work_dir.iterdir()) == []


@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a POSIX shell script as the editor")
def test_run_editor_expands_user_in_file_name(base_app, recording_editor, monkeypatch) -> None:
    received, _ = recording_editor
    monkeypatch.setenv("HOME", "/fake/home")

    base_app.run_editor("~/notes.txt")

    assert received.read_text() == "/fake/home/notes.txt"


@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a POSIX shell script as the editor")
def test_run_editor_sets_last_result_to_return_code(base_app, recording_editor) -> None:
    base_app.last_result = None

    base_app.run_editor("notes.txt")

    assert base_app.last_result == 0


@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a POSIX shell script as the editor")
def test_edit_does_not_run_editor_when_shell_is_disabled(base_app, recording_editor) -> None:
    """edit runs an OS program, so disabling the shell command keeps stopping it."""
    received, _ = recording_editor
    base_app.disable_command("shell", "shell is disabled")

    _out, err = run_cmd(base_app, "edit notes.txt")

    assert err == ["shell is disabled"]
    assert not received.exists()


def test_run_editor_raises_when_shell_is_removed(base_app, monkeypatch) -> None:
    base_app.editor = "fooedit"
    popen_mock = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", popen_mock)
    monkeypatch.delattr("cmd2.Cmd.do_shell")

    with pytest.raises(AttributeError):
        base_app.run_editor("notes.txt")

    popen_mock.assert_not_called()


def test_quote_shell_arg_windows_wraps_in_double_quotes(monkeypatch) -> None:
    """cmd.exe treats &, |, <, > and ^ literally only inside double quotes."""
    monkeypatch.setattr(sys, "platform", "win32")

    assert utils._quote_shell_arg("a&calc.txt") == '"a&calc.txt"'
    assert utils._quote_shell_arg("my file.txt") == '"my file.txt"'


def test_quote_shell_arg_windows_rejects_double_quote(monkeypatch) -> None:
    """A double quote cannot be escaped for cmd.exe, and no Windows file name contains one."""
    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(ValueError, match="double quote"):
        utils._quote_shell_arg('a" & calc & ".txt')


def test_base_py_interactive(base_app) -> None:
    # Mock out the InteractiveConsole.interact() call so we don't actually wait for a user's response on stdin
    m = mock.MagicMock(name="interact")
    InteractiveConsole.interact = m

    run_cmd(base_app, "py")

    # Make sure our mock was called once and only once
    m.assert_called_once()


def test_base_cmdloop_with_startup_commands() -> None:
    intro = "Hello World, this is an intro ..."

    # Need to patch sys.argv so cmd2 doesn't think it was called with arguments equal to the py.test args
    testargs = ["prog", "quit"]
    expected = intro + "\n"

    with mock.patch.object(sys, "argv", testargs):
        app = create_outsim_app()

    # Run the command loop with custom intro
    app.cmdloop(intro=intro)

    out = app.stdout.getvalue()
    assert out == expected


def test_base_cmdloop_without_startup_commands(monkeypatch) -> None:
    # Need to patch sys.argv so cmd2 doesn't think it was called with arguments equal to the py.test args
    testargs = ["prog"]
    with mock.patch.object(sys, "argv", testargs):
        app = create_outsim_app()

    app.intro = "Hello World, this is an intro ..."

    read_command_mock = mock.MagicMock(name="_read_command_line", return_value="quit")
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    expected = app.intro + "\n"

    # Run the command loop
    app.cmdloop()
    out = app.stdout.getvalue()
    assert out == expected


def test_cmdfinalizations_runs(base_app, monkeypatch) -> None:
    """Make sure _run_cmdfinalization_hooks is run after each command."""
    with (
        mock.patch("sys.stdin.isatty", mock.MagicMock(name="isatty", return_value=True)),
        mock.patch("sys.stdin.fileno", mock.MagicMock(name="fileno", return_value=0)),
    ):
        monkeypatch.setattr(base_app.stdin, "fileno", lambda: 0)
        monkeypatch.setattr(base_app.stdin, "isatty", lambda: True)

        cmd_fin = mock.MagicMock(name="cmdfinalization")
        monkeypatch.setattr("cmd2.Cmd._run_cmdfinalization_hooks", cmd_fin)

        base_app.onecmd_plus_hooks("help")
        cmd_fin.assert_called_once()


@pytest.mark.skipif(sys.platform.startswith("win"), reason="termios is not available on Windows")
def test_restore_termios_settings_is_left_to_a_running_application(base_app, monkeypatch) -> None:
    """A command which get_bottom_toolbar() runs at the prompt finishes while the prompt reads keys in raw mode.

    Restoring the settings there would leave the prompt a cooked terminal, which echoes each key and passes keys on only at
    Enter. So the prompt, which sets the terminal back as it stops, is left to do it.
    """
    import termios

    tcsetattr = mock.Mock()
    monkeypatch.setattr(termios, "tcsetattr", tcsetattr)
    base_app._initial_termios_settings = ["dummy settings"]
    monkeypatch.setattr(base_app.stdin, "isatty", lambda: True)
    monkeypatch.setattr(base_app.stdin, "fileno", lambda: 0)
    results = []

    def toolbar() -> str:
        if not results:
            results.append(base_app.onecmd_plus_hooks("help"))
        return "toolbar"

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        # The prompt draws its first frame, toolbar included, before it reads the Enter which ends it.
        pipe.send_text("\r")
        PromptSession(bottom_toolbar=toolbar).prompt()

    assert results == [False]
    tcsetattr.assert_not_called()


@pytest.mark.skipif(sys.platform.startswith("win"), reason="termios is not available on Windows")
@pytest.mark.parametrize(
    ("is_tty", "settings_set", "raised_exception", "should_call"),
    [
        (True, True, None, True),
        (True, True, "termios_error", True),
        (True, True, "unsupported_operation", True),
        (False, True, None, False),
        (True, False, None, False),
    ],
)
def test_restore_termios_settings(base_app, monkeypatch, is_tty, settings_set, raised_exception, should_call):
    """Test that terminal settings are restored after a command and that errors are suppressed."""
    import io
    import termios  # Mock termios since it's imported within the method

    termios_mock = mock.MagicMock()
    # The error attribute needs to be the actual exception for isinstance checks
    termios_mock.error = termios.error
    monkeypatch.setitem(sys.modules, "termios", termios_mock)

    # Set the exception to be raised by tcsetattr
    if raised_exception == "termios_error":
        termios_mock.tcsetattr.side_effect = termios.error("test termios error")
    elif raised_exception == "unsupported_operation":
        termios_mock.tcsetattr.side_effect = io.UnsupportedOperation("test io error")

    # Set initial termios settings so the logic will run
    if settings_set:
        termios_settings = ["dummy settings"]
        base_app._initial_termios_settings = termios_settings
    else:
        base_app._initial_termios_settings = None
        termios_settings = None  # for the assert

    # Mock stdin to make it look like a TTY
    monkeypatch.setattr(base_app.stdin, "isatty", lambda: is_tty)
    monkeypatch.setattr(base_app.stdin, "fileno", lambda: 0)

    # Run a command to trigger _run_cmdfinalization_hooks
    # This should not raise an exception
    base_app.onecmd_plus_hooks("help")

    # Verify that tcsetattr was called with the correct arguments
    if should_call:
        termios_mock.tcsetattr.assert_called_once_with(0, termios_mock.TCSANOW, termios_settings)
    else:
        termios_mock.tcsetattr.assert_not_called()


@pytest.mark.skipif(sys.platform.startswith("win"), reason="termios is not available on Windows")
def test_restore_termios_settings_is_left_to_a_display_on_its_own_thread(base_app, monkeypatch) -> None:
    """A command run from the toolbar's callback finishes on the display's own thread, which reads keys in raw mode.

    Restoring the settings there would leave the display a cooked terminal, so the display, which sets the terminal back
    as it stops, is left to do it.
    """
    from cmd2 import command_toolbar

    termios_mock = mock.MagicMock()
    termios_mock.error = OSError
    monkeypatch.setitem(sys.modules, "termios", termios_mock)
    base_app._initial_termios_settings = ["dummy settings"]
    monkeypatch.setattr(base_app.stdin, "isatty", lambda: True)
    monkeypatch.setattr(base_app.stdin, "fileno", lambda: 0)

    def run_on_display_thread() -> None:
        command_toolbar._display_thread.active = True
        base_app.onecmd_plus_hooks("help")

    thread = threading.Thread(target=run_on_display_thread)
    thread.start()
    thread.join()
    termios_mock.tcsetattr.assert_not_called()


def test_sigint_handler(base_app) -> None:
    # No KeyboardInterrupt should be raised when using sigint_protection
    with base_app.sigint_protection:
        base_app.sigint_handler(signal.SIGINT, 1)

    # Without sigint_protection, a KeyboardInterrupt is raised
    with pytest.raises(KeyboardInterrupt):
        base_app.sigint_handler(signal.SIGINT, 1)


def test_raise_keyboard_interrupt(base_app) -> None:
    with pytest.raises(KeyboardInterrupt) as excinfo:
        base_app._raise_keyboard_interrupt()
    assert "Got a keyboard interrupt" in str(excinfo.value)


class FullTerminal(io.RawIOBase):
    """A terminal which can't take more output for now. A Ctrl-C arrives while a write to it waits."""

    def __init__(self, interrupts: int = 1) -> None:
        self.shown = b""
        self.interrupts = interrupts

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        if self.interrupts:
            self.interrupts -= 1
            signal.raise_signal(signal.SIGINT)
        self.shown += bytes(data)
        return len(data)


class ChattyApp(cmd2.Cmd):
    """An app whose commands write to a full terminal."""

    def __init__(self, interrupts: int = 1) -> None:
        super().__init__(allow_cli_args=False)
        self.terminal = FullTerminal(interrupts)
        self.stdout = io.TextIOWrapper(io.BufferedWriter(self.terminal), encoding="utf-8", newline="\n")

    def do_chat(self, _: cmd2.Statement) -> None:
        self.poutput("chat")

    def do_chat_on(self, _: cmd2.Statement) -> None:
        with contextlib.suppress(KeyboardInterrupt):
            self.poutput("chat")

    def do_interrupted(self, _: cmd2.Statement) -> None:
        self.poutput("interrupted")
        signal.raise_signal(signal.SIGINT)


@pytest.fixture
def ctrl_c_handler() -> Iterator[Callable[[cmd2.Cmd], None]]:
    """Give Ctrl-C to an app, as cmdloop() does."""
    original = signal.getsignal(signal.SIGINT)
    yield lambda app: signal.signal(signal.SIGINT, app.sigint_handler)
    signal.signal(signal.SIGINT, original)


def test_ctrl_c_during_a_write_stops_a_script(ctrl_c_handler, capsys) -> None:
    """Python lets a signal handler write nothing to a stream which is being written to. Ctrl-C still means Ctrl-C."""
    app = ChattyApp()
    ctrl_c_handler(app)

    assert not app.runcmds_plus_hooks(["chat", "chat"], stop_on_keyboard_interrupt=True)

    # What was being written is there once, and its line is ended after the write rather than from the handler.
    assert app.terminal.shown == b"chat\n\n"
    assert capsys.readouterr().err.splitlines() == ["Got a keyboard interrupt"]


def test_ctrl_c_which_a_command_handles_still_ends_the_line(ctrl_c_handler) -> None:
    app = ChattyApp()
    ctrl_c_handler(app)

    app.onecmd_plus_hooks("chat_on")
    assert app.terminal.shown == b"chat\n\n"

    # That is done once.
    app.onecmd_plus_hooks("chat")
    assert app.terminal.shown == b"chat\n\nchat\n"


def test_second_ctrl_c_does_not_end_the_command_loop(ctrl_c_handler) -> None:
    """The terminal is still full as the line is ended. Finalization hooks run whatever happens there."""
    app = ChattyApp(interrupts=2)
    ctrl_c_handler(app)
    finalized = []

    def finalize(data: plugin.CommandFinalizationData) -> plugin.CommandFinalizationData:
        finalized.append(data.stop)
        return data

    app.register_cmdfinalization_hook(finalize)

    assert not app.onecmd_plus_hooks("chat")
    assert finalized == [False]


@pytest.mark.parametrize("in_script", [False, True])
def test_ctrl_c_ends_the_line_on_the_terminal_and_not_in_a_file(ctrl_c_handler, tmp_path, in_script) -> None:
    """The terminal shows the ^C, wherever the output of the command goes."""
    app = ChattyApp(interrupts=0)
    ctrl_c_handler(app)
    target = tmp_path / "output.txt"
    command = "interrupted"
    if in_script:
        script = tmp_path / "script.txt"
        script.write_text("interrupted\n")
        command = f"run_script {su.quote(str(script))}"

    app.onecmd_plus_hooks(f"{command} > {su.quote(str(target))}")

    assert target.read_text() == "interrupted\n"
    assert app.terminal.shown == b"\n"


@pytest.mark.parametrize("closed", [False, True], ids=["broken", "closed"])
def test_ctrl_c_is_raised_although_nothing_can_be_written(base_app, monkeypatch, closed) -> None:
    stream = mock.MagicMock(spec=io.StringIO)
    stream.write.side_effect = ValueError("I/O operation on closed file") if closed else OSError(5, "Input/output error")
    monkeypatch.setattr(base_app, "stdout", stream)
    with pytest.raises(KeyboardInterrupt):
        base_app.sigint_handler(signal.SIGINT, None)


@pytest.mark.parametrize("name", ["stdout", "stderr"])
def test_output_which_cannot_be_written_is_not_written_later(base_app, monkeypatch, name) -> None:
    """Rich keeps what it failed to write, so a console used again would fail for as long as the app runs."""
    written = io.BytesIO()
    stream = io.TextIOWrapper(written, encoding="ascii", newline="\n", write_through=True)
    monkeypatch.setattr(base_app if name == "stdout" else sys, name, stream)

    base_app.print_to(stream, "before")
    with pytest.raises(UnicodeEncodeError):
        base_app.print_to(stream, "caf\N{LATIN SMALL LETTER E WITH ACUTE}")
    base_app.print_to(stream, "after")

    assert written.getvalue() == b"before\nafter\n"


@pytest.mark.skipif(sys.platform.startswith("win"), reason="SIGTERM only handled on Linux/Mac")
def test_termination_signal_handler(base_app) -> None:
    with pytest.raises(SystemExit) as excinfo:
        base_app.termination_signal_handler(signal.SIGHUP, 1)
    assert excinfo.value.code == signal.SIGHUP + 128

    with pytest.raises(SystemExit) as excinfo:
        base_app.termination_signal_handler(signal.SIGTERM, 1)
    assert excinfo.value.code == signal.SIGTERM + 128


class HookFailureApp(cmd2.Cmd):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # register a postparsing hook method
        self.register_postparsing_hook(self.postparsing_precmd)

    def postparsing_precmd(self, data: cmd2.plugin.PostparsingData) -> cmd2.plugin.PostparsingData:
        """Simulate precmd hook failure."""
        data.stop = True
        return data


@pytest.fixture
def hook_failure():
    return HookFailureApp()


def test_precmd_hook_success(base_app) -> None:
    out = base_app.onecmd_plus_hooks("help")
    assert out is False


def test_precmd_hook_failure(hook_failure) -> None:
    out = hook_failure.onecmd_plus_hooks("help")
    assert out is True


class SayApp(cmd2.Cmd):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

    def do_say(self, arg) -> None:
        self.poutput(arg)


@pytest.fixture
def say_app():
    app = SayApp(allow_cli_args=False)
    app.stdout = utils.StdSim(app.stdout)
    return app


def test_ctrl_c_at_prompt(say_app, monkeypatch) -> None:
    read_command_mock = mock.MagicMock(name="_read_command_line")
    read_command_mock.side_effect = ["say hello", KeyboardInterrupt(), "say goodbye", "quit"]
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    say_app.cmdloop()

    # And verify the expected output to stdout
    out = say_app.stdout.getvalue()
    assert out == "hello\n^C\ngoodbye\n"


def test_ctrl_d_at_prompt(say_app, monkeypatch) -> None:
    read_command_mock = mock.MagicMock(name="_read_command_line")
    read_command_mock.side_effect = ["say hello", EOFError()]
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    say_app.cmdloop()

    # And verify the expected output to stdout
    out = say_app.stdout.getvalue()
    assert out == "hello\n\n"


def _run_until_alerts_processed(app: cmd2.Cmd, pipe_input) -> None:
    """Quit only once the alert worker has finished the queued batch.

    Sending quit before starting the prompt races command input against the alert
    worker. Observe the worker returning to its condition wait after draining the
    queue, so even a stale prompt-only alert (which emits nothing) is accounted for.
    """
    assert app._alert_queue
    processed = threading.Event()
    wait_for = app._alert_condition.wait_for

    def observe_wait(predicate, timeout=None):
        # The worker still holds the condition here; all effects of the previous
        # batch, including printing or invalidation, have completed.
        if not app._alert_queue:
            processed.set()
        return wait_for(predicate, timeout)

    def quit_after_processing() -> None:
        try:
            assert processed.wait(timeout=5), "the alert worker never finished the queued batch"
        finally:
            # Also release the prompt on failure, so the assertion cannot hang it.
            pipe_input.send_text("quit\n")

    with mock.patch.object(app._alert_condition, "wait_for", side_effect=observe_wait), ThreadPoolExecutor() as executor:
        interaction = executor.submit(quit_after_processing)
        app._cmdloop()
        interaction.result(timeout=5)


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
@pytest.mark.parametrize(
    ("msg", "prompt", "is_stale"),
    [
        ("msg_text", None, False),
        ("msg_text", "new_prompt> ", False),
        ("msg_text", "new_prompt> ", True),
        (None, "new_prompt> ", False),
        (None, "new_prompt> ", True),
        # Blank prompt is acceptable
        ("msg_text", "", False),
        (None, "", False),
    ],
)
def test_async_alert(base_app: cmd2.Cmd, msg: str, prompt: str, is_stale: bool) -> None:
    import time

    with (
        mock.patch("cmd2.cmd2.print_formatted_text") as mock_print,
        mock.patch("cmd2.cmd2.get_app") as mock_get_app,
    ):
        # Set up the chained mock: get_app() returns mock_app, which has invalidate()
        mock_app = mock.MagicMock()
        mock_get_app.return_value = mock_app

        base_app.add_alert(msg=msg, prompt=prompt)
        alert = base_app._alert_queue[0]

        # Stale means alert was created before the current prompt.
        if is_stale:
            # In the past
            alert.timestamp = 0.0
        else:
            # In the future
            alert.timestamp = time.monotonic() + 99999999

        with create_pipe_input() as pipe_input:
            base_app.main_session = PromptSession(
                input=pipe_input,
                output=DummyOutput(),
                history=base_app.main_session.history,
                completer=base_app.main_session.completer,
            )
            _run_until_alerts_processed(base_app, pipe_input)

            # If there was a message, patch_stdout handles the redraw (no invalidate)
            if msg:
                assert msg in str(mock_print.call_args_list[0])
                mock_app.invalidate.assert_not_called()

            # If there's only a prompt update, we expect invalidate() only if not continuation/stale
            elif prompt is not None:
                if is_stale:
                    mock_app.invalidate.assert_not_called()
                else:
                    mock_app.invalidate.assert_called_once()

            # The state of base_app.prompt should always be correct regardless of redraw
            if prompt is not None:
                if is_stale:
                    assert base_app.prompt != prompt
                else:
                    assert base_app.prompt == prompt


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_async_alert_rich(base_app: cmd2.Cmd) -> None:
    from prompt_toolkit.formatted_text import ANSI
    from rich.table import Table

    table = Table("Header")
    table.add_row("Value")

    with (
        mock.patch("cmd2.cmd2.print_formatted_text") as mock_print,
        mock.patch("cmd2.cmd2.get_app") as mock_get_app,
    ):
        mock_app = mock.MagicMock()
        mock_get_app.return_value = mock_app

        # Add alert with a Rich table
        base_app.add_alert(msg=table, soft_wrap=False)

        with create_pipe_input() as pipe_input:
            base_app.main_session = PromptSession(
                input=pipe_input,
                output=DummyOutput(),
                history=base_app.main_session.history,
                completer=base_app.main_session.completer,
            )
            _run_until_alerts_processed(base_app, pipe_input)

            # Verify that print_formatted_text was called with a formatted ANSI object
            assert mock_print.called
            args, _kwargs = mock_print.call_args
            printed_arg = args[0]
            assert isinstance(printed_arg, ANSI)

            # The printed text should contain our table values
            assert "Header" in printed_arg.value
            assert "Value" in printed_arg.value


def test_add_alert(base_app: cmd2.Cmd) -> None:
    base_app._alert_queue.clear()

    # Nothing is added when both are None
    base_app.add_alert(msg=None, prompt=None)
    assert not base_app._alert_queue

    # Test that soft_wrap defaults to True
    base_app.add_alert(msg="Hello", prompt=None)
    last_alert = base_app._alert_queue[-1]
    assert last_alert.msg == "Hello"
    assert last_alert.soft_wrap is True
    assert last_alert.prompt is None

    # Test that soft_wrap can be set to True
    base_app.add_alert(msg="Hello", soft_wrap=True, prompt=None)
    last_alert = base_app._alert_queue[-1]
    assert last_alert.msg == "Hello"
    assert last_alert.soft_wrap is True
    assert last_alert.prompt is None

    # Test that soft_wrap can be set to False
    base_app.add_alert(msg="Hello", soft_wrap=False, prompt=None)
    last_alert = base_app._alert_queue[-1]
    assert last_alert.msg == "Hello"
    assert last_alert.soft_wrap is False
    assert last_alert.prompt is None

    # Test only prompt
    base_app.add_alert(msg=None, prompt="prompt> ")
    last_alert = base_app._alert_queue[-1]
    assert last_alert.msg is None
    assert last_alert.soft_wrap is True
    assert last_alert.prompt == "prompt> "


def test_visible_prompt() -> None:
    app = cmd2.Cmd()

    # This prompt has nothing which needs to be stripped
    app.prompt = "(Cmd) "
    assert app.visible_prompt == app.prompt
    assert su.str_width(app.prompt) == len(app.prompt)

    # This prompt has color which needs to be stripped
    color_prompt = stylize("InColor", style=Color.CYAN) + "> "
    app.prompt = color_prompt
    assert app.visible_prompt == "InColor> "
    assert su.str_width(app.prompt) == len("InColor> ")


class HelpApp(cmd2.Cmd):
    """Class for testing custom help_* methods which override docstring help."""

    DEFAULT_CATEGORY = "My Default Category."
    MISC_HEADER = "Various topics found here."

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.doc_leader = "I now present you with a list of help topics."

    def do_squat(self, arg) -> None:
        """This docstring help will never be shown because the help_squat method overrides it."""

    def help_squat(self) -> None:
        self.stdout.write("This command does diddly squat...\n")

    def do_edit(self, arg) -> None:
        """This overrides the edit command and does nothing."""

    # This command has no help text
    def do_no_help(self, arg) -> None:
        pass

    def do_multiline_docstr(self, arg) -> None:
        """This documentation
        is multiple lines
        and there are no
        tabs
        """

    def help_physics(self):
        """A miscellaneous help topic."""
        self.poutput("Here is some help on physics.")

    parser_cmd_parser = cmd2.Cmd2ArgumentParser(description="This is the description.")

    @cmd2.with_argparser(parser_cmd_parser)
    def do_parser_cmd(self, args) -> None:
        """This is the docstring."""


@pytest.fixture
def help_app():
    return HelpApp()


def test_help_headers(capsys) -> None:
    help_app = HelpApp()
    help_app.onecmd_plus_hooks("help")
    out, _err = capsys.readouterr()

    assert help_app.doc_leader in out
    assert HelpApp.DEFAULT_CATEGORY in out
    assert HelpApp.MISC_HEADER in out
    assert help_app.last_result is True


def test_custom_command_help(help_app) -> None:
    out, _err = run_cmd(help_app, "help squat")
    expected = normalize("This command does diddly squat...")
    assert out == expected
    assert help_app.last_result is True


def test_custom_help_menu(help_app) -> None:
    out, _err = run_cmd(help_app, "help")
    verify_help_text(help_app, out)
    assert help_app.last_result is True


def test_help_no_help(help_app) -> None:
    _out, err = run_cmd(help_app, "help no_help")
    assert err[0].startswith("No help on no_help")
    assert help_app.last_result is False


def test_help_overridden_method(help_app) -> None:
    out, _err = run_cmd(help_app, "help edit")
    expected = normalize("This overrides the edit command and does nothing.")
    assert out == expected
    assert help_app.last_result is True


def test_help_multiline_docstring(help_app) -> None:
    out, _err = run_cmd(help_app, "help multiline_docstr")
    expected = normalize("This documentation\nis multiple lines\nand there are no\ntabs")
    assert out == expected
    assert help_app.last_result is True


def test_miscellaneous_help_topic(help_app) -> None:
    out, _err = run_cmd(help_app, "help physics")
    expected = normalize("Here is some help on physics.")
    assert out == expected
    assert help_app.last_result is True


def test_help_verbose(help_app: HelpApp) -> None:
    out, _err = run_cmd(help_app, "help --verbose")
    expected_verbose = utils.strip_doc_annotations(help_app.do_parser_cmd.__doc__)
    verify_help_text(help_app, out, verbose_strings=[expected_verbose])


def test_help_verbose_with_fake_command(capsys) -> None:
    """Verify that only actual command functions appear in verbose output."""
    help_app = HelpApp()

    cmds = ["alias", "fake_command"]
    help_app._print_documented_command_topics(help_app.DEFAULT_CATEGORY, cmds, verbose=True)
    out, _err = capsys.readouterr()
    assert cmds[0] in out
    assert cmds[1] not in out


def test_ipy_help(base_app: cmd2.Cmd) -> None:
    """Verify that help for ipy builds its parser and displays correctly."""
    out, err = run_cmd(base_app, "help ipy")
    assert "Run an interactive IPython shell." in out
    assert not err


def test_render_columns_no_strs(help_app: HelpApp) -> None:
    no_strs = []
    result = help_app.render_columns(no_strs)
    assert result == ""


def test_render_columns_one_str(help_app: HelpApp) -> None:
    one_str = ["one_string"]
    result = help_app.render_columns(one_str)
    assert result == "one_string"


def test_render_columns_too_wide(help_app: HelpApp) -> None:
    commands = ["kind_of_long_string", "a_slightly_longer_string"]
    result = help_app.render_columns(commands, display_width=10)

    expected = "kind_of_long_string     \na_slightly_longer_string"
    assert result == expected


def test_columnize(capsys: pytest.CaptureFixture[str]) -> None:
    help_app = HelpApp()
    items = ["one", "two"]
    help_app.columnize(items)
    out, _err = capsys.readouterr()

    # poutput() adds a newline at the end.
    expected = "one  two\n"
    assert out == expected


class HelpCategoriesApp(cmd2.Cmd):
    """Class for testing custom help_* methods which override docstring help."""

    SOME_CATEGORY = "Some Category"
    CUSTOM_CATEGORY = "Custom Category"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

    @cmd2.with_category("Some Category")
    def do_diddly(self, arg) -> None:
        """This command does diddly"""

    # This command will be in the "Some Category" section of the help menu even though it has no docstring
    @cmd2.with_category(SOME_CATEGORY)
    def do_cat_nodoc(self, arg) -> None:
        pass

    # This command will show in the category labeled with DEFAULT_CATEGORY
    def do_squat(self, arg) -> None:
        """This docstring help will never be shown because the help_squat method overrides it."""

    def help_squat(self) -> None:
        self.stdout.write("This command does diddly squat...\n")

    def do_edit(self, arg) -> None:
        """This overrides the edit command and does nothing."""

    cmd2.categorize((do_squat, do_edit), CUSTOM_CATEGORY)


@pytest.fixture
def helpcat_app():
    return HelpCategoriesApp()


def test_help_cat_base(helpcat_app) -> None:
    out, _err = run_cmd(helpcat_app, "help")
    assert helpcat_app.last_result is True
    verify_help_text(helpcat_app, out)

    help_text = "".join(out)
    assert helpcat_app.CUSTOM_CATEGORY in help_text
    assert helpcat_app.SOME_CATEGORY in help_text
    assert helpcat_app.DEFAULT_CATEGORY in help_text


def test_help_cat_verbose(helpcat_app) -> None:
    out, _err = run_cmd(helpcat_app, "help --verbose")
    assert helpcat_app.last_result is True
    verify_help_text(helpcat_app, out)

    help_text = "".join(out)
    assert helpcat_app.CUSTOM_CATEGORY in help_text
    assert helpcat_app.SOME_CATEGORY in help_text
    assert helpcat_app.DEFAULT_CATEGORY in help_text


class SelectApp(cmd2.Cmd):
    def do_eat(self, arg) -> None:
        """Eat something, with a selection of sauces to choose from."""
        # Pass in a single string of space-separated selections
        sauce = self.select("sweet salty", "Sauce? ")
        result = "{food} with {sauce} sauce, yum!"
        result = result.format(food=arg, sauce=sauce)
        self.stdout.write(result + "\n")

    def do_study(self, arg) -> None:
        """Learn something, with a selection of subjects to choose from."""
        # Pass in a list of strings for selections
        subject = self.select(["math", "science"], "Subject? ")
        result = f"Good luck learning {subject}!\n"
        self.stdout.write(result)

    def do_procrastinate(self, arg) -> None:
        """Waste time in your manner of choice."""
        # Pass in a list of tuples for selections
        leisure_activity = self.select(
            [("Netflix and chill", "Netflix"), ("YouTube", "WebSurfing")], "How would you like to procrastinate? "
        )
        result = f"Have fun procrasinating with {leisure_activity}!\n"
        self.stdout.write(result)

    def do_play(self, arg) -> None:
        """Play your favorite musical instrument."""
        # Pass in an uneven list of tuples for selections
        instrument = self.select([("Guitar", "Electric Guitar"), ("Drums",)], "Instrument? ")
        result = f"Charm us with the {instrument}...\n"
        self.stdout.write(result)

    def do_return_type(self, arg) -> None:
        """Test that return values can be non-strings"""
        choice = self.select([(1, "Integer"), ("test_str", "String"), (self.do_play, "Method")], "Choice? ")
        result = f"The return type is {type(choice)}\n"
        self.stdout.write(result)


@pytest.fixture
def select_app():
    return SelectApp()


def test_select_options(select_app, monkeypatch) -> None:
    read_input_mock = mock.MagicMock(name="read_input", return_value="2")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    food = "bacon"
    out, _err = run_cmd(select_app, f"eat {food}")
    expected = normalize(
        f"""
   1. sweet
   2. salty
{food} with salty sauce, yum!
"""
    )

    # Make sure our mock was called with the expected arguments
    read_input_mock.assert_called_once_with("Sauce? ")

    # And verify the expected output to stdout
    assert out == expected


def test_select_invalid_option_too_big(select_app, monkeypatch) -> None:
    read_input_mock = mock.MagicMock(name="read_input")

    # If side_effect is an iterable then each call to the mock will return the next value from the iterable.
    read_input_mock.side_effect = ["3", "1"]  # First pass an invalid selection, then pass a valid one
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    food = "fish"
    out, _err = run_cmd(select_app, f"eat {food}")
    expected = normalize(
        f"""
   1. sweet
   2. salty
'3' isn't a valid choice. Pick a number between 1 and 2:
{food} with sweet sauce, yum!
"""
    )

    # Make sure our mock was called exactly twice with the expected arguments
    arg = "Sauce? "
    calls = [mock.call(arg), mock.call(arg)]
    read_input_mock.assert_has_calls(calls)
    assert read_input_mock.call_count == 2

    # And verify the expected output to stdout
    assert out == expected


def test_select_invalid_option_too_small(select_app, monkeypatch) -> None:
    read_input_mock = mock.MagicMock(name="read_input")

    # If side_effect is an iterable then each call to the mock will return the next value from the iterable.
    read_input_mock.side_effect = ["0", "1"]  # First pass an invalid selection, then pass a valid one
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    food = "fish"
    out, _err = run_cmd(select_app, f"eat {food}")
    expected = normalize(
        f"""
   1. sweet
   2. salty
'0' isn't a valid choice. Pick a number between 1 and 2:
{food} with sweet sauce, yum!
"""
    )

    # Make sure our mock was called exactly twice with the expected arguments
    arg = "Sauce? "
    calls = [mock.call(arg), mock.call(arg)]
    read_input_mock.assert_has_calls(calls)
    assert read_input_mock.call_count == 2

    # And verify the expected output to stdout
    assert out == expected


def test_select_list_of_strings(select_app, monkeypatch) -> None:
    read_input_mock = mock.MagicMock(name="read_input", return_value="2")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    out, _err = run_cmd(select_app, "study")
    expected = normalize(
        """
   1. math
   2. science
Good luck learning {}!
""".format("science")
    )

    # Make sure our mock was called with the expected arguments
    read_input_mock.assert_called_once_with("Subject? ")

    # And verify the expected output to stdout
    assert out == expected


def test_select_list_of_tuples(select_app, monkeypatch) -> None:
    read_input_mock = mock.MagicMock(name="read_input", return_value="2")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    out, _err = run_cmd(select_app, "procrastinate")
    expected = normalize(
        """
   1. Netflix
   2. WebSurfing
Have fun procrasinating with {}!
""".format("YouTube")
    )

    # Make sure our mock was called with the expected arguments
    read_input_mock.assert_called_once_with("How would you like to procrastinate? ")

    # And verify the expected output to stdout
    assert out == expected


def test_select_uneven_list_of_tuples(select_app, monkeypatch) -> None:
    read_input_mock = mock.MagicMock(name="read_input", return_value="2")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    out, _err = run_cmd(select_app, "play")
    expected = normalize(
        """
   1. Electric Guitar
   2. Drums
Charm us with the {}...
""".format("Drums")
    )

    # Make sure our mock was called with the expected arguments
    read_input_mock.assert_called_once_with("Instrument? ")

    # And verify the expected output to stdout
    assert out == expected


@pytest.mark.parametrize(
    ("selection", "type_str"),
    [
        ("1", "<class 'int'>"),
        ("2", "<class 'str'>"),
        ("3", "<class 'method'>"),
    ],
)
def test_select_return_type(select_app, monkeypatch, selection, type_str) -> None:
    read_input_mock = mock.MagicMock(name="read_input", return_value=selection)
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    out, _err = run_cmd(select_app, "return_type")
    expected = normalize(
        f"""
   1. Integer
   2. String
   3. Method
The return type is {type_str}
"""
    )

    # Make sure our mock was called with the expected arguments
    read_input_mock.assert_called_once_with("Choice? ")

    # And verify the expected output to stdout
    assert out == expected


def test_select_eof(select_app, monkeypatch) -> None:
    # Ctrl-D during select causes an EOFError that just reprompts the user
    read_input_mock = mock.MagicMock(name="read_input", side_effect=[EOFError, 2])
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    food = "fish"
    _out, _err = run_cmd(select_app, f"eat {food}")

    # Make sure our mock was called exactly twice with the expected arguments
    arg = "Sauce? "
    calls = [mock.call(arg), mock.call(arg)]
    read_input_mock.assert_has_calls(calls)
    assert read_input_mock.call_count == 2


def test_select_ctrl_c(outsim_app, monkeypatch) -> None:
    # Ctrl-C during select prints ^C and raises a KeyboardInterrupt
    read_input_mock = mock.MagicMock(name="read_input", side_effect=KeyboardInterrupt)
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    with pytest.raises(KeyboardInterrupt):
        outsim_app.select([("Guitar", "Electric Guitar"), ("Drums",)], "Instrument? ")

    out = outsim_app.stdout.getvalue()
    assert out.rstrip().endswith("^C")


def test_select_choice_tty(outsim_app, monkeypatch) -> None:
    # Mock choice to return the second option, which the menu identifies by its position
    choice_mock = mock.MagicMock(name="choice", return_value=1)
    monkeypatch.setattr("cmd2.cmd2.choice", choice_mock)

    prompt = "Sauce? "
    options = ["sweet", "salty"]

    with create_pipe_input() as pipe_input:
        outsim_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
        )

        result = outsim_app.select(options, prompt)

    assert result == "salty"
    choice_mock.assert_called_once_with(message=prompt, options=[(0, "sweet"), (1, "salty")])


def test_select_choice_tty_none_value(outsim_app, monkeypatch) -> None:
    # Cancel once, then choose the entry whose value is None.
    def choose(*, message, options):
        if choice_mock.call_count == 1:
            return None
        assert choice_mock.call_count == 2
        return options[1][0]

    choice_mock = mock.Mock(side_effect=choose)
    monkeypatch.setattr("cmd2.cmd2.choice", choice_mock)

    with create_pipe_input() as pipe_input:
        outsim_app.main_session = PromptSession(input=pipe_input, output=DummyOutput())
        result = outsim_app.select([("red", "Red"), (None, "No color")])

    assert result is None
    assert choice_mock.call_count == 2


@pytest.mark.parametrize(
    ("keys", "selected"),
    [
        pytest.param("\r", 0, id="first entry"),
        pytest.param("\x1b[B\r", 1, id="entry whose value is None"),
    ],
)
def test_select_choice_tty_menu_does_not_compare_values(outsim_app, keys, selected) -> None:
    # The menu compares the values it is given with ==, and this one can be compared only with its own kind or None.
    class Color:
        def __init__(self, name: str) -> None:
            self.name = name

        def __eq__(self, other: object) -> bool:
            if other is None:
                return False
            return self.name == other.name

        def __hash__(self) -> int:
            return hash(self.name)

    options = [(Color("red"), "Red"), (None, "No color")]

    # Drive the real menu, since a mock of choice() compares nothing.
    with create_pipe_input() as pipe_input:
        pipe_input.send_text(keys)
        outsim_app.main_session = PromptSession(input=pipe_input, output=DummyOutput())
        result = outsim_app.select(options)

    assert result is options[selected][0]


def test_select_choice_tty_ctrl_c(outsim_app, monkeypatch) -> None:
    # Mock choice to raise KeyboardInterrupt
    choice_mock = mock.MagicMock(name="choice", side_effect=KeyboardInterrupt)
    monkeypatch.setattr("cmd2.cmd2.choice", choice_mock)

    prompt = "Sauce? "
    options = ["sweet", "salty"]

    # Mock isatty to be True for both stdin and stdout
    with create_pipe_input() as pipe_input:
        outsim_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
        )

        with pytest.raises(KeyboardInterrupt):
            outsim_app.select(options, prompt)

        out = outsim_app.stdout.getvalue()
    assert out.rstrip().endswith("^C")


def test_select_uneven_tuples_labels(outsim_app, monkeypatch) -> None:
    # Test that uneven tuples still work and labels are handled correctly
    # Case 1: (value, label) - normal
    # Case 2: (value,) - label should be value
    # Case 3: (value, None) - label should be value
    options = [("v1", "l1"), ("v2",), ("v3", None)]

    # Mock read_input to return '1'
    read_input_mock = mock.MagicMock(name="read_input", return_value="1")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    result = outsim_app.select(options, "Choice? ")
    assert result == "v1"

    out = outsim_app.stdout.getvalue()
    assert "1. l1" in out
    assert "2. v2" in out
    assert "3. v3" in out


def test_select_indexable_no_len(outsim_app, monkeypatch) -> None:
    # Test that an object with __getitem__ but no __len__ works.
    # This covers the except (IndexError, TypeError) block in select()
    class IndexableNoLen:
        def __getitem__(self, item: int) -> str:
            if item == 0:
                return "value"
            raise IndexError

    # Mock read_input to return '1'
    read_input_mock = mock.MagicMock(name="read_input", return_value="1")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    options = [IndexableNoLen()]
    result = outsim_app.select(options, "Choice? ")
    assert result == "value"

    out = outsim_app.stdout.getvalue()
    assert "1. value" in out


class HelpNoDocstringApp(cmd2.Cmd):
    greet_parser = cmd2.Cmd2ArgumentParser()
    greet_parser.add_argument("-s", "--shout", action="store_true", help="N00B EMULATION MODE")

    @cmd2.with_argparser(greet_parser, with_unknown_args=True)
    def do_greet(self, opts, arg) -> None:
        arg = "".join(arg)
        if opts.shout:
            arg = arg.upper()
        self.stdout.write(arg + "\n")


def test_help_with_no_docstring(capsys) -> None:
    app = HelpNoDocstringApp()
    app.onecmd_plus_hooks("greet -h")
    out, err = capsys.readouterr()
    assert err == ""
    assert (
        out
        == """Usage: greet [-h] [-s]

Options:
  -h, --help   show this help message and exit
  -s, --shout  N00B EMULATION MODE

"""
    )


class MultilineApp(cmd2.Cmd):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, multiline_commands=["orate"], **kwargs)

    orate_parser = cmd2.Cmd2ArgumentParser()
    orate_parser.add_argument("-s", "--shout", action="store_true", help="N00B EMULATION MODE")

    @cmd2.with_argparser(orate_parser, with_unknown_args=True)
    def do_orate(self, opts, arg) -> None:
        arg = "".join(arg)
        if opts.shout:
            arg = arg.upper()
        self.stdout.write(arg + "\n")


@pytest.fixture
def multiline_app():
    return MultilineApp()


def test_multiline_complete_empty_statement_raises_exception(multiline_app) -> None:
    with pytest.raises(exceptions.EmptyStatement):
        multiline_app._complete_statement("")


def test_multiline_complete_statement_without_terminator(multiline_app, monkeypatch) -> None:
    read_command_mock = mock.MagicMock(name="_read_command_line", return_value="\n")
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    command = "orate"
    args = "hello world"
    line = f"{command} {args}"
    statement = multiline_app._complete_statement(line)
    assert statement == args
    assert statement.command == command
    assert statement.multiline_command


def test_multiline_complete_statement_with_unclosed_quotes(multiline_app, monkeypatch) -> None:
    read_command_mock = mock.MagicMock(name="_read_command_line", side_effect=["quotes", '" now closed;'])
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    line = 'orate hi "partially open'
    statement = multiline_app._complete_statement(line)
    assert statement == 'hi "partially open\nquotes\n" now closed'
    assert statement.command == "orate"
    assert statement.multiline_command
    assert statement.terminator == ";"


def test_multiline_input_line_to_statement(multiline_app, monkeypatch) -> None:
    # Verify _input_line_to_statement saves the fully entered input line for multiline commands
    read_command_mock = mock.MagicMock(name="_read_command_line", side_effect=["person", "\n"])
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    line = "orate hi"
    statement = multiline_app._input_line_to_statement(line)
    assert statement.raw == "orate hi\nperson\n\n"
    assert statement == "hi person"
    assert statement.command == "orate"
    assert statement.multiline_command


def test_multiline_history_added(multiline_app, monkeypatch) -> None:
    # Test that multiline commands are added to history as a single item
    run_cmd(multiline_app, "history --clear")

    read_command_mock = mock.MagicMock(name="_read_command_line", side_effect=["person", "\n"])
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    # run_cmd calls onecmd_plus_hooks which triggers history addition
    run_cmd(multiline_app, "orate hi")

    assert len(multiline_app.history) == 1
    assert multiline_app.history.get(1).raw == "orate hi\nperson\n\n"


def test_multiline_history_with_quotes(multiline_app, monkeypatch) -> None:
    # Test combined multiline command with quotes is added to history correctly
    run_cmd(multiline_app, "history --clear")

    read_command_mock = mock.MagicMock(name="_read_command_line", side_effect=["  and spaces  ", ' "', " in", "quotes.", ";"])
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    line = 'orate Look, "There are newlines'
    run_cmd(multiline_app, line)

    assert len(multiline_app.history) == 1
    history_item = multiline_app.history.get(1)
    history_lines = history_item.raw.splitlines()
    assert history_lines[0] == 'orate Look, "There are newlines'
    assert history_lines[1] == "  and spaces  "
    assert history_lines[2] == ' "'
    assert history_lines[3] == " in"
    assert history_lines[4] == "quotes."
    assert history_lines[5] == ";"


def test_multiline_complete_statement_eof(multiline_app, monkeypatch):
    # Mock poutput to verify it's called
    poutput_mock = mock.MagicMock(name="poutput")
    monkeypatch.setattr(multiline_app, "poutput", poutput_mock)

    read_raw_mock = mock.MagicMock(name="_read_raw_input", side_effect=EOFError)
    monkeypatch.setattr("cmd2.Cmd._read_raw_input", read_raw_mock)

    command = "orate"
    args = "hello world"
    line = f"{command} {args}"

    # This should call _read_command_line, get 'eof', set nextline to '\n',
    # and then parse the line with the newline terminator.
    statement = multiline_app._complete_statement(line)

    assert statement.command == command
    assert statement.args == args
    assert statement.terminator == "\n"

    # Verify that poutput('\n') was called
    poutput_mock.assert_called_once_with("\n")


class CommandResultApp(cmd2.Cmd):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

    def do_affirmative(self, arg) -> None:
        self.last_result = cmd2.CommandResult(arg, data=True)

    def do_negative(self, arg) -> None:
        self.last_result = cmd2.CommandResult(arg, data=False)

    def do_affirmative_no_data(self, arg) -> None:
        self.last_result = cmd2.CommandResult(arg)

    def do_negative_no_data(self, arg) -> None:
        self.last_result = cmd2.CommandResult("", arg)


@pytest.fixture
def commandresult_app():
    return CommandResultApp()


def test_commandresult_truthy(commandresult_app) -> None:
    arg = "foo"
    run_cmd(commandresult_app, f"affirmative {arg}")
    assert commandresult_app.last_result
    assert commandresult_app.last_result == cmd2.CommandResult(arg, data=True)

    run_cmd(commandresult_app, f"affirmative_no_data {arg}")
    assert commandresult_app.last_result
    assert commandresult_app.last_result == cmd2.CommandResult(arg)


def test_commandresult_falsy(commandresult_app) -> None:
    arg = "bar"
    run_cmd(commandresult_app, f"negative {arg}")
    assert not commandresult_app.last_result
    assert commandresult_app.last_result == cmd2.CommandResult(arg, data=False)

    run_cmd(commandresult_app, f"negative_no_data {arg}")
    assert not commandresult_app.last_result
    assert commandresult_app.last_result == cmd2.CommandResult("", arg)


@pytest.mark.skipif(sys.platform.startswith("win"), reason="Test is problematic on GitHub Actions Windows runners")
def test_is_text_file_bad_input(base_app) -> None:
    # Test with a non-existent file
    with pytest.raises(FileNotFoundError):
        utils.is_text_file("does_not_exist.txt")

    # Test with a directory
    with pytest.raises(IsADirectoryError):
        utils.is_text_file(".")


def test__eof(base_app) -> None:
    base_app.do_quit = mock.MagicMock(return_value=True)
    assert base_app.do__eof("")
    base_app.do_quit.assert_called_once_with("")


def test_quit(base_app) -> None:
    assert base_app.do_quit("")
    assert base_app.last_result is True


def test_echo(capsys) -> None:
    app = cmd2.Cmd()
    app.echo = True
    commands = ["help history"]

    app.runcmds_plus_hooks(commands)

    out, _err = capsys.readouterr()
    assert out.startswith(f"{app.prompt}{commands[0]}\nUsage: history")


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_read_raw_input_tty(base_app: cmd2.Cmd) -> None:
    with create_pipe_input() as pipe_input:
        base_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
            history=base_app.main_session.history,
            completer=base_app.main_session.completer,
        )
        pipe_input.send_text("foo\n")

        result = base_app._read_raw_input("prompt> ", base_app.main_session)
        assert result == "foo"


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_read_raw_input_tty_strips_trailing_newlines(base_app: cmd2.Cmd) -> None:
    """Test trailing newlines are removed from what a terminal session returns."""
    with create_pipe_input() as pipe_input:
        # This session has none of cmd2's key bindings, so prompt-toolkit inserts a paste into the
        # buffer with its newline.
        session: PromptSession[str] = PromptSession(input=pipe_input, output=DummyOutput())
        pipe_input.send_text("\x1b[200~foo\n\x1b[201~\r")

        result = base_app._read_raw_input("prompt> ", session)
        assert result == "foo"


def test_read_raw_input_interactive_pipe(capsys) -> None:
    prompt = "prompt> "
    app = cmd2.Cmd(stdin=io.StringIO("input from pipe\n"))
    app.interactive_pipe = True
    result = app._read_raw_input(prompt, app.main_session)
    assert result == "input from pipe"

    # In interactive mode, _read_raw_input() prints the prompt.
    captured = capsys.readouterr()
    assert captured.out == prompt


def test_read_raw_input_non_interactive_pipe_echo_off(capsys) -> None:
    prompt = "prompt> "
    app = cmd2.Cmd(stdin=io.StringIO("input from pipe\n"))
    app.interactive_pipe = False
    app.echo = False
    result = app._read_raw_input(prompt, app.main_session)
    assert result == "input from pipe"

    # When not echoing in non-interactive mode, _read_raw_input() prints nothing.
    captured = capsys.readouterr()
    assert not captured.out


def test_read_raw_input_non_interactive_pipe_echo_on(capsys) -> None:
    prompt = "prompt> "
    app = cmd2.Cmd(stdin=io.StringIO("input from pipe\n"))
    app.interactive_pipe = False
    app.echo = True
    result = app._read_raw_input(prompt, app.main_session)
    assert result == "input from pipe"

    # When echoing in non-interactive mode, _read_raw_input() prints the prompt and input text.
    captured = capsys.readouterr()
    assert f"{prompt}input from pipe\n" == captured.out


def test_read_raw_input_eof() -> None:
    app = cmd2.Cmd(stdin=io.StringIO(""))
    with pytest.raises(EOFError):
        app._read_raw_input("prompt> ", app.main_session)


def test_resolve_completer_none(base_app: cmd2.Cmd) -> None:
    completer = base_app._resolve_completer()
    assert isinstance(completer, DummyCompleter)


def test_resolve_completer_with_choices(base_app: cmd2.Cmd) -> None:
    from cmd2.pt_utils import Cmd2Completer

    choices = ["apple", "banana", "cherry"]
    completer = base_app._resolve_completer(choices=choices)
    assert isinstance(completer, Cmd2Completer)

    # Verify contents
    settings = completer.custom_settings
    assert settings is not None

    action = settings.parser._actions[-1]
    assert action.choices == choices
    assert not settings.preserve_quotes


@pytest.mark.parametrize("make_choices", [iter, lambda values: (value for value in values)])
def test_resolve_completer_with_iterator_choices(base_app: cmd2.Cmd, make_choices) -> None:
    from prompt_toolkit.document import Document

    values = ["apple", "apricot", "banana"]
    completer = base_app._resolve_completer(choices=make_choices(values))

    action = completer.custom_settings.parser._actions[-1]
    assert action.choices == tuple(values)

    # The choices are still available on every completion, not used up before the first one
    for _ in range(2):
        completions = list(completer.get_completions(Document("ap"), None))
        assert [completion.text for completion in completions] == ["apple", "apricot"]


def test_resolve_completer_with_empty_iterator_choices(base_app: cmd2.Cmd) -> None:
    completer = base_app._resolve_completer(choices=iter([]))
    assert isinstance(completer, DummyCompleter)


def test_resolve_completer_with_choices_provider(base_app: cmd2.Cmd) -> None:
    from cmd2.pt_utils import Cmd2Completer

    mock_provider = mock.MagicMock()
    completer = base_app._resolve_completer(choices_provider=mock_provider)
    assert isinstance(completer, Cmd2Completer)

    # Verify contents
    settings = completer.custom_settings
    assert settings is not None

    action = settings.parser._actions[-1]
    assert action.get_choices_provider() == mock_provider
    assert not settings.preserve_quotes


def test_resolve_completer_with_completer(base_app: cmd2.Cmd) -> None:
    """Verify that providing choices creates a Cmd2Completer with a generated parser."""
    from cmd2.pt_utils import Cmd2Completer

    mock_completer = mock.MagicMock()
    completer = base_app._resolve_completer(completer=mock_completer)
    assert isinstance(completer, Cmd2Completer)

    # Verify contents
    settings = completer.custom_settings
    assert settings is not None

    action = settings.parser._actions[-1]
    assert action.get_completer() == mock_completer
    assert not settings.preserve_quotes


def test_resolve_completer_with_parser(base_app: cmd2.Cmd) -> None:
    from cmd2.pt_utils import Cmd2Completer

    mock_parser = mock.MagicMock()
    completer = base_app._resolve_completer(parser=mock_parser)
    assert isinstance(completer, Cmd2Completer)

    # Verify contents
    settings = completer.custom_settings
    assert settings is not None

    assert settings.parser == mock_parser
    assert not settings.preserve_quotes


def test_resolve_completer_with_bad_input(base_app: cmd2.Cmd) -> None:
    mock_provider = mock.MagicMock()
    mock_completer = mock.MagicMock()
    mock_parser = mock.MagicMock()

    with pytest.raises(ValueError) as excinfo:  # noqa: PT011
        base_app._resolve_completer(
            choices=[],
            choices_provider=mock_provider,
            completer=mock_completer,
            parser=mock_parser,
        )

    assert "None of the following parameters can be used alongside a parser" in str(excinfo.value)


def test_custom_stdout() -> None:
    # Create a custom file-like object (e.g., an in-memory string buffer)
    custom_output = io.StringIO()

    # Instantiate cmd2.Cmd with the custom_output as stdout
    my_app = cmd2.Cmd(stdout=custom_output)

    # Simulate a command
    my_app.onecmd("help")

    # Retrieve the output from the custom_output buffer
    captured_output = custom_output.getvalue()
    assert "history" in captured_output


def test_read_command_line_eof(base_app, monkeypatch) -> None:
    """Test that _read_command_line passes up EOFErrors."""
    read_raw_mock = mock.MagicMock(name="_read_raw_input", side_effect=EOFError)
    monkeypatch.setattr("cmd2.Cmd._read_raw_input", read_raw_mock)

    with pytest.raises(EOFError):
        base_app._read_command_line("Prompt> ")


def test_read_input_eof(base_app, monkeypatch) -> None:
    """Test that read_input passes up EOFErrors."""
    read_raw_mock = mock.MagicMock(name="_read_raw_input", side_effect=EOFError)
    monkeypatch.setattr("cmd2.Cmd._read_raw_input", read_raw_mock)

    with pytest.raises(EOFError):
        base_app.read_input("Prompt> ")


def test_read_secret(base_app, monkeypatch):
    """Test read_secret passes is_password=True to _read_raw_input."""
    with mock.patch.object(base_app, "_read_raw_input") as mock_reader:
        mock_reader.return_value = "my_secret"

        secret = base_app.read_secret("Secret: ")

        assert secret == "my_secret"
        # Verify it called _read_raw_input with is_password=True
        args, kwargs = mock_reader.call_args
        assert args[0] == "Secret: "
        assert kwargs["is_password"] is True


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        pytest.param("my_secret\n", "my_secret", id="LF"),
        pytest.param("my_secret\r", "my_secret", id="CR"),
        pytest.param("my_secret\r\n", "my_secret", id="CRLF"),
        pytest.param("my_secret\n\n", "my_secret", id="several trailing newlines"),
        pytest.param("\nmy_secret\n", "my_secret", id="leading newline"),
        pytest.param("line1\nline2\r\nline3\n", "line1\nline2\nline3", id="several lines"),
        pytest.param("\n", "", id="only a newline"),
    ],
)
def test_read_secret_bracketed_paste(base_app, pasted: str, expected: str) -> None:
    """Test a paste which ends in a newline is submitted whole, and none of it reaches the next prompt."""
    with create_pipe_input() as pipe_input:
        base_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
        )

        # Send the answer to the next prompt along with the paste. If the paste doesn't submit the
        # secret, that answer ends up in the secret instead of the prompt waiting for an Enter.
        pipe_input.send_text(f"\x1b[200~{pasted}\x1b[201~next\r")
        assert base_app.read_secret("Secret: ") == expected

        # Nothing which was pasted is left over as input to the prompt which runs next.
        assert base_app.read_input("Next: ") == "next"


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_read_secret_bracketed_paste_without_trailing_newline(base_app) -> None:
    """Test a paste which doesn't end in a newline is inserted and waits for Enter."""
    with create_pipe_input() as pipe_input:
        base_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
        )

        # The newline inside the paste is kept and doesn't submit. The typed text and Enter do.
        pipe_input.send_text("\x1b[200~line1\nli\x1b[201~ne2\r")
        assert base_app.read_secret("Secret: ") == "line1\nline2"


def test_read_secret_eof(base_app, monkeypatch):
    """Test that read_secret passes up EOFErrors."""
    read_raw_mock = mock.MagicMock(name="_read_raw_input", side_effect=EOFError)
    monkeypatch.setattr("cmd2.Cmd._read_raw_input", read_raw_mock)

    with pytest.raises(EOFError):
        base_app.read_secret("Secret: ")


def _capture_nested_session(app, call):
    """Run `call` and return the real PromptSession cmd2 built for the nested prompt."""
    captured = []

    def fake_read_raw_input(prompt, session, **kwargs):
        captured.append(session)
        return "typed"

    with mock.patch.object(app, "_read_raw_input", side_effect=fake_read_raw_input):
        call()
    assert len(captured) == 1
    return captured[0]


def test_read_input_session_shows_the_bottom_toolbar(base_app) -> None:
    """A nested prompt keeps the persistent toolbar instead of dropping it.

    read_input() builds its own PromptSession, so without being told about the
    toolbar the bar simply vanishes for as long as the nested prompt is up.
    """
    base_app.main_session.bottom_toolbar = base_app.get_bottom_toolbar

    session = _capture_nested_session(base_app, lambda: base_app.read_input("Prompt> "))

    assert session.bottom_toolbar == base_app.get_bottom_toolbar


def test_read_input_session_inherits_refresh_interval(base_app) -> None:
    """A toolbar clock keeps ticking while the nested prompt waits for input."""
    base_app.main_session.bottom_toolbar = base_app.get_bottom_toolbar
    base_app.main_session.refresh_interval = 0.25

    session = _capture_nested_session(base_app, lambda: base_app.read_input("Prompt> "))

    assert session.refresh_interval == 0.25


def test_read_secret_session_shows_the_bottom_toolbar(base_app) -> None:
    """Reading a secret keeps the persistent toolbar; the bar is not the secret."""
    base_app.main_session.bottom_toolbar = base_app.get_bottom_toolbar

    session = _capture_nested_session(base_app, lambda: base_app.read_secret("Secret: "))

    assert session.bottom_toolbar == base_app.get_bottom_toolbar


def test_read_secret_session_inherits_refresh_interval(base_app) -> None:
    """A toolbar clock keeps ticking while a secret is being entered."""
    base_app.main_session.bottom_toolbar = base_app.get_bottom_toolbar
    base_app.main_session.refresh_interval = 0.25

    session = _capture_nested_session(base_app, lambda: base_app.read_secret("Secret: "))

    assert session.refresh_interval == 0.25


@pytest.mark.parametrize("method", ["read_input", "read_secret"])
def test_nested_prompt_has_no_toolbar_when_the_app_has_none(base_app, method) -> None:
    """An app without a bottom toolbar must not sprout one at a nested prompt."""
    assert base_app.main_session.bottom_toolbar is None

    session = _capture_nested_session(base_app, lambda: getattr(base_app, method)("Prompt> "))

    assert session.bottom_toolbar is None


def test_read_input_passes_all_arguments_to_resolver(base_app):
    mock_choices = ["choice1", "choice2"]
    mock_provider = mock.MagicMock(name="provider")
    mock_completer = mock.MagicMock(name="completer")
    mock_parser = mock.MagicMock(name="parser")

    with (
        mock.patch.object(base_app, "_resolve_completer") as mock_resolver,
        mock.patch.object(base_app, "_read_raw_input") as mock_reader,
    ):
        mock_resolver.return_value = mock.MagicMock()
        mock_reader.return_value = mock.MagicMock()

        base_app.read_input(
            prompt="Enter command: ",
            history=["prev_cmd"],
            preserve_quotes=True,
            choices=mock_choices,
            choices_provider=mock_provider,
            completer=mock_completer,
            parser=mock_parser,
        )

        mock_resolver.assert_called_once_with(
            preserve_quotes=True,
            choices=mock_choices,
            choices_provider=mock_provider,
            completer=mock_completer,
            parser=mock_parser,
        )


def test_read_input_history_is_passed_to_session(base_app, monkeypatch, mocker):
    mock_session_cls = mocker.patch("cmd2.cmd2.PromptSession")
    mock_history_cls = mocker.patch("cmd2.cmd2.InMemoryHistory")
    read_raw_mock = mocker.MagicMock(name="_read_raw_input", return_value="command")
    monkeypatch.setattr("cmd2.Cmd._read_raw_input", read_raw_mock)

    # Test with custom history first
    my_history_list = ["help", "help alias", "help help"]
    base_app.read_input(history=my_history_list)
    mock_history_cls.assert_called_once_with(my_history_list)

    called_kwargs = mock_session_cls.call_args.kwargs
    assert called_kwargs["history"] == mock_history_cls.return_value

    # Test with no history
    mock_history_cls.reset_mock()
    mock_session_cls.reset_mock()
    my_history_list = ["help", "help alias", "help help"]
    base_app.read_input(history=None)
    mock_history_cls.assert_called_once_with()

    called_kwargs = mock_session_cls.call_args.kwargs
    assert called_kwargs["history"] == mock_history_cls.return_value


def test_read_raw_input_session_usage_and_restore(base_app, mocker):
    mock_session = mocker.MagicMock(name="temp_session")
    base_app.main_session = mocker.MagicMock(name="main_session")

    # Make sure we look like a terminal
    mocker.patch.object(base_app, "_is_tty_session", return_value=True)

    command_text = "help alias"

    def check_and_return_input(*args, **kwargs):
        # Check if the active session was the one we passed in
        assert base_app.active_session == mock_session
        return command_text

    mock_session.prompt.side_effect = check_and_return_input

    # Mock patch_stdout to prevent it from attempting to access the Windows
    # console buffer in a Windows test environment.
    with mock.patch("cmd2.cmd2.patch_stdout"):
        result = base_app._read_raw_input("prompt> ", mock_session)

    assert result == command_text

    # Check if session.prompt() was called
    mock_session.prompt.assert_called_once()

    # Verify that active session was restored
    assert base_app.active_session == base_app.main_session


def test_read_raw_input_restores_on_error(base_app, mocker):
    mock_session = mocker.MagicMock()
    base_app.main_session = mocker.MagicMock(name="main_session")

    # Make sure we look like a terminal
    mocker.patch.object(base_app, "_is_tty_session", return_value=True)

    def check_and_raise(*args, **kwargs):
        # Check if the active session was the one we passed in
        assert base_app.active_session == mock_session
        raise KeyboardInterrupt

    mock_session.prompt.side_effect = check_and_raise

    # Mock patch_stdout to prevent it from attempting to access the Windows
    # console buffer in a Windows test environment.
    with mock.patch("cmd2.cmd2.patch_stdout"), pytest.raises(KeyboardInterrupt):
        base_app._read_raw_input("prompt> ", mock_session)

    # Even though an error occurred, the finally block restored active session
    assert base_app.active_session == base_app.main_session


def test_poutput_string(outsim_app) -> None:
    msg = "This is a test"
    outsim_app.poutput(msg)
    out = outsim_app.stdout.getvalue()
    expected = msg + "\n"
    assert out == expected


def test_poutput_zero(outsim_app) -> None:
    msg = 0
    outsim_app.poutput(msg)
    out = outsim_app.stdout.getvalue()
    expected = str(msg) + "\n"
    assert out == expected


def test_poutput_empty_string(outsim_app) -> None:
    msg = ""
    outsim_app.poutput(msg)
    out = outsim_app.stdout.getvalue()
    expected = "\n"
    assert out == expected


def test_poutput_none(outsim_app) -> None:
    msg = None
    outsim_app.poutput(msg)
    out = outsim_app.stdout.getvalue()
    expected = "None\n"
    assert out == expected


@with_ansi_style(ru.AllowStyle.ALWAYS)
@pytest.mark.parametrize(
    # Test a Rich Text and a string.
    ("styled_msg", "expected"),
    [
        (Text("A Text object", style="cyan"), "\x1b[36mA Text object\x1b[0m\n"),
        (su.stylize("A str object", style="blue"), "\x1b[34mA str object\x1b[0m\n"),
    ],
)
def test_poutput_ansi_always(styled_msg, expected, outsim_app) -> None:
    outsim_app.poutput(styled_msg)
    out = outsim_app.stdout.getvalue()
    assert out == expected


@with_ansi_style(ru.AllowStyle.NEVER)
@pytest.mark.parametrize(
    # Test a Rich Text and a string.
    ("styled_msg", "expected"),
    [
        (Text("A Text object", style="cyan"), "A Text object\n"),
        (su.stylize("A str object", style="blue"), "A str object\n"),
    ],
)
def test_poutput_ansi_never(styled_msg, expected, outsim_app) -> None:
    outsim_app.poutput(styled_msg)
    out = outsim_app.stdout.getvalue()
    assert out == expected


@with_ansi_style(ru.AllowStyle.TERMINAL)
def test_poutput_ansi_terminal(outsim_app) -> None:
    """Test that AllowStyle.TERMINAL strips style when redirecting."""
    msg = "testing..."
    colored_msg = Text(msg, style="cyan")
    outsim_app._redirecting = True
    outsim_app.poutput(colored_msg)
    out = outsim_app.stdout.getvalue()
    expected = msg + "\n"
    assert out == expected


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_poutput_highlight(outsim_app):
    outsim_app.poutput("My IP Address is 192.168.1.100.", highlight=True)
    out = outsim_app.stdout.getvalue()
    assert out == "My IP Address is \x1b[1;92m192.168.1.100\x1b[0m.\n"


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_poutput_markup(outsim_app):
    outsim_app.poutput("The leaves are [green]green[/green].", markup=True)
    out = outsim_app.stdout.getvalue()
    assert out == "The leaves are \x1b[32mgreen\x1b[0m.\n"


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_poutput_emoji(outsim_app):
    outsim_app.poutput("Look at the emoji :1234:.", emoji=True)
    out = outsim_app.stdout.getvalue()
    assert out == "Look at the emoji 🔢.\n"


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_poutput_justify_and_width(outsim_app):
    rich_print_kwargs = {"width": 10}

    # Use a styled-string when justifying to check if its display width is correct.
    outsim_app.poutput(
        su.stylize("Hello", style="blue"),
        justify="right",
        rich_print_kwargs=rich_print_kwargs,
    )
    out = outsim_app.stdout.getvalue()
    assert out == "     \x1b[34mHello\x1b[0m\n"


def test_rich_print_kwargs(outsim_app):
    rich_print_kwargs = {"no_wrap": True, "overflow": "ellipsis", "width": 10}

    outsim_app.poutput(
        "This is longer than width.",
        soft_wrap=False,
        rich_print_kwargs=rich_print_kwargs,
    )
    out = outsim_app.stdout.getvalue()
    assert out.startswith("This is l…\n")


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_poutput_pretty_print(outsim_app):
    """Test that cmd2 passes objects through so they can be pretty-printed when highlighting is enabled."""
    dictionary = {1: "hello", 2: "person", 3: "who", 4: "codes"}

    outsim_app.poutput(dictionary, highlight=True)
    out = outsim_app.stdout.getvalue()
    assert out.startswith("\x1b[1m{\x1b[0m\x1b[1;36m1\x1b[0m: \x1b[32m'hello'\x1b[0m")


@pytest.mark.parametrize(
    "stream",
    ["stdout", "stderr"],
)
@pytest.mark.parametrize(
    ("emoji", "markup", "highlight"),
    [
        (True, True, True),
        (False, False, False),
        (True, False, True),
    ],
)
def test_get_core_print_console_caching(base_app: cmd2.Cmd, stream: str, emoji: bool, markup: bool, highlight: bool) -> None:
    """Test that printing consoles are cached and reused when settings match."""
    file = sys.stderr if stream == "stderr" else base_app.stdout

    # Initial creation
    console1 = base_app._get_core_print_console(
        file=file,
        emoji=emoji,
        markup=markup,
        highlight=highlight,
    )

    # Verify it's in the cache
    cached = getattr(base_app._console_cache, stream)
    assert cached is console1

    # Identical request should return the same object
    console2 = base_app._get_core_print_console(
        file=file,
        emoji=emoji,
        markup=markup,
        highlight=highlight,
    )
    assert console2 is console1


@pytest.mark.parametrize(
    "stream",
    ["stdout", "stderr"],
)
def test_get_core_print_console_invalidation(base_app: cmd2.Cmd, stream: str) -> None:
    """Test that changing settings, theme, or ALLOW_STYLE invalidates the cache."""
    file = sys.stderr if stream == "stderr" else base_app.stdout

    # Initial creation
    console1 = base_app._get_core_print_console(
        file=file,
        emoji=True,
        markup=True,
        highlight=True,
    )

    # Changing emoji should create a new console
    console2 = base_app._get_core_print_console(
        file=file,
        emoji=False,
        markup=True,
        highlight=True,
    )
    assert console2 is not console1
    assert getattr(base_app._console_cache, stream) is console2

    # Changing markup should create a new console
    console3 = base_app._get_core_print_console(
        file=file,
        emoji=False,
        markup=False,
        highlight=True,
    )
    assert console3 is not console2
    assert getattr(base_app._console_cache, stream) is console3

    # Changing highlight should create a new console
    console4 = base_app._get_core_print_console(
        file=file,
        emoji=False,
        markup=False,
        highlight=False,
    )
    assert console4 is not console3
    assert getattr(base_app._console_cache, stream) is console4

    # Changing ALLOW_STYLE should create a new console
    orig_allow_style = ru.ALLOW_STYLE
    try:
        ru.ALLOW_STYLE = ru.AllowStyle.ALWAYS if orig_allow_style != ru.AllowStyle.ALWAYS else ru.AllowStyle.NEVER
        console5 = base_app._get_core_print_console(
            file=file,
            emoji=False,
            markup=False,
            highlight=False,
        )
        assert console5 is not console4
        assert getattr(base_app._console_cache, stream) is console5
    finally:
        ru.ALLOW_STYLE = orig_allow_style

    # Changing the theme object should create a new console
    from rich.theme import Theme

    from cmd2 import theme

    old_theme = theme.get_theme()
    try:
        theme._THEME = Theme()
        console6 = base_app._get_core_print_console(
            file=file,
            emoji=False,
            markup=False,
            highlight=False,
        )
        assert console6 is not console5
        assert getattr(base_app._console_cache, stream) is console6
    finally:
        theme._THEME = old_theme


def test_get_core_print_console_non_cached(base_app: cmd2.Cmd) -> None:
    """Test that arbitrary file objects are not cached."""
    file = io.StringIO()

    console1 = base_app._get_core_print_console(
        file=file,
        emoji=True,
        markup=True,
        highlight=True,
    )

    # Cache for stdout/stderr should still be None (assuming they haven't been touched yet)
    assert base_app._console_cache.stdout is None
    assert base_app._console_cache.stderr is None

    # A second request for the same file should still create a new object
    console2 = base_app._get_core_print_console(
        file=file,
        emoji=True,
        markup=True,
        highlight=True,
    )
    assert console2 is not console1


def test_broken_pipe_error(outsim_app, monkeypatch, capsys):
    write_mock = mock.MagicMock()
    write_mock.side_effect = BrokenPipeError
    monkeypatch.setattr("cmd2.utils.StdSim.write", write_mock)

    outsim_app.broken_pipe_warning = "The pipe broke"
    outsim_app.poutput("My test string")

    out, err = capsys.readouterr()
    assert not out
    assert outsim_app.broken_pipe_warning in err


# These are invalid names for aliases and macros
invalid_command_name = [
    '""',  # Blank name
    constants.COMMENT_CHAR,
    "!no_shortcut",
    '">"',
    '"no>pe"',
    '"no spaces"',
    '"nopipe|"',
    '"noterm;"',
    'noembedded"quotes',
]


def test_get_alias_choices(base_app: cmd2.Cmd) -> None:
    run_cmd(base_app, "alias create fake run_pyscript")
    run_cmd(base_app, "alias create ls !ls -hal")

    choices = base_app._get_alias_choices()

    aliases = base_app.aliases
    assert len(choices) == len(aliases)

    for cur_choice in choices:
        assert cur_choice.text in aliases
        assert cur_choice.display_meta == aliases[cur_choice.text]
        assert cur_choice.table_data == (aliases[cur_choice.text],)


def test_get_macro_choices(base_app: cmd2.Cmd) -> None:
    run_cmd(base_app, "macro create foo !echo foo")
    run_cmd(base_app, "macro create bar !echo bar")

    choices = base_app._get_macro_choices()

    macros = base_app.macros
    assert len(choices) == len(macros)

    for cur_choice in choices:
        assert cur_choice.text in macros
        assert cur_choice.display_meta == macros[cur_choice.text].value
        assert cur_choice.table_data == (macros[cur_choice.text].value,)


def test_get_commands_aliases_and_macros_choices(base_app: cmd2.Cmd) -> None:
    # Add an alias and a macro
    run_cmd(base_app, "alias create fake_alias help")
    run_cmd(base_app, "macro create fake_macro !echo macro")

    # Add a command without a docstring
    import types

    def do_no_doc(self, arg):
        pass

    base_app.do_no_doc = types.MethodType(do_no_doc, base_app)

    choices = base_app._get_commands_aliases_and_macros_choices()

    # All visible commands + our new command + alias + macro
    expected_count = len(base_app.get_visible_commands()) + len(base_app.aliases) + len(base_app.macros)
    assert len(choices) == expected_count

    # Verify alias
    alias_item = next((item for item in choices if item == "fake_alias"), None)
    assert alias_item is not None
    assert alias_item.display_meta == "Alias for: help"

    # Verify macro
    macro_item = next((item for item in choices if item == "fake_macro"), None)
    assert macro_item is not None
    assert macro_item.display_meta == "Macro: !echo macro"

    # Verify command with docstring (help)
    help_item = next((item for item in choices if item == "help"), None)
    assert help_item is not None
    # First line of help docstring
    assert "List available commands" in help_item.display_meta

    # Verify command without docstring
    no_doc_item = next((item for item in choices if item == "no_doc"), None)
    assert no_doc_item is not None
    assert no_doc_item.display_meta == ""


def test_get_settable_choices(base_app: cmd2.Cmd) -> None:
    choices = base_app._get_settable_choices()
    assert len(choices) == len(base_app.settables)

    for cur_choice in choices:
        cur_settable = base_app.settables.get(cur_choice.text)
        assert cur_settable is not None

        # Convert fields so we can compare them
        str_value = str(cur_settable.value)

        choice_value = cur_choice.table_data[0]
        if isinstance(choice_value, Text):
            choice_value = ru.rich_text_to_string(choice_value)

        choice_description = cur_choice.table_data[1]
        if isinstance(choice_description, Text):
            choice_description = ru.rich_text_to_string(choice_description)

        assert str_value in cur_choice.display_meta
        assert choice_value == str_value
        assert choice_description == cur_settable.description


def test_alias_no_subcommand(base_app) -> None:
    _out, err = run_cmd(base_app, "alias")
    assert "Usage: alias [-h]" in err[0]
    assert "Error: the following arguments are required: SUBCOMMAND" in err[1]


def test_alias_create(base_app) -> None:
    # Create the alias
    out, err = run_cmd(base_app, "alias create fake run_pyscript")
    assert out == normalize("Alias 'fake' created")
    assert base_app.last_result is True

    # Use the alias
    out, err = run_cmd(base_app, "fake")
    assert "the following arguments are required: script_path" in err[1]

    # See a list of aliases
    out, err = run_cmd(base_app, "alias list")
    assert out == normalize("alias create fake run_pyscript")
    assert len(base_app.last_result) == len(base_app.aliases)
    assert base_app.last_result["fake"] == "run_pyscript"

    # Look up the new alias
    out, err = run_cmd(base_app, "alias list fake")
    assert out == normalize("alias create fake run_pyscript")
    assert len(base_app.last_result) == 1
    assert base_app.last_result["fake"] == "run_pyscript"

    # Overwrite alias
    out, err = run_cmd(base_app, "alias create fake help")
    assert out == normalize("Alias 'fake' overwritten")
    assert base_app.last_result is True

    # Look up the updated alias
    out, err = run_cmd(base_app, "alias list fake")
    assert out == normalize("alias create fake help")
    assert len(base_app.last_result) == 1
    assert base_app.last_result["fake"] == "help"


def test_nested_alias_usage(base_app) -> None:
    run_cmd(base_app, "alias create nested help")
    run_cmd(base_app, "alias create wrapper nested")
    nested_out = run_cmd(base_app, "nested")
    wrapper_out = run_cmd(base_app, "wrapper")
    help_out = run_cmd(base_app, "help")

    assert nested_out == wrapper_out == help_out


def test_alias_create_with_quoted_tokens(base_app) -> None:
    """Demonstrate that quotes in alias value will be preserved"""
    alias_name = "fake"
    alias_command = 'help ">" "out file.txt" ";"'
    create_command = f"alias create {alias_name} {alias_command}"

    # Create the alias
    out, _err = run_cmd(base_app, create_command)
    assert out == normalize("Alias 'fake' created")

    # Look up the new alias and verify all quotes are preserved
    out, _err = run_cmd(base_app, "alias list fake")
    assert out == normalize(create_command)
    assert len(base_app.last_result) == 1
    assert base_app.last_result[alias_name] == alias_command


@pytest.mark.parametrize("alias_name", invalid_command_name)
def test_alias_create_invalid_name(base_app, alias_name, capsys) -> None:
    _out, err = run_cmd(base_app, f"alias create {alias_name} help")
    assert "Invalid alias name" in err[0]
    assert base_app.last_result is False


def test_alias_create_with_command_name(base_app) -> None:
    _out, err = run_cmd(base_app, "alias create help stuff")
    assert "Alias cannot have the same name as a command" in err[0]
    assert base_app.last_result is False


def test_alias_create_with_macro_name(base_app) -> None:
    macro = "my_macro"
    run_cmd(base_app, f"macro create {macro} help")
    _out, err = run_cmd(base_app, f"alias create {macro} help")
    assert "Alias cannot have the same name as a macro" in err[0]
    assert base_app.last_result is False


def test_alias_that_resolves_into_comment(base_app) -> None:
    # Create the alias
    out, err = run_cmd(base_app, "alias create fake " + constants.COMMENT_CHAR + " blah blah")
    assert out == normalize("Alias 'fake' created")

    # Use the alias
    out, err = run_cmd(base_app, "fake")
    assert not out
    assert not err


def test_alias_list_invalid_alias(base_app) -> None:
    # Look up invalid alias
    _out, err = run_cmd(base_app, "alias list invalid")
    assert "Alias 'invalid' not found" in err[0]
    assert base_app.last_result == {}


def test_alias_delete(base_app) -> None:
    # Create an alias
    run_cmd(base_app, "alias create fake run_pyscript")

    # Delete the alias
    out, _err = run_cmd(base_app, "alias delete fake")
    assert out == normalize("Alias 'fake' deleted")
    assert base_app.last_result is True


def test_alias_delete_all(base_app) -> None:
    out, _err = run_cmd(base_app, "alias delete --all")
    assert out == normalize("All aliases deleted")
    assert base_app.last_result is True


def test_alias_delete_non_existing(base_app) -> None:
    _out, err = run_cmd(base_app, "alias delete fake")
    assert "Alias 'fake' does not exist" in err[0]
    assert base_app.last_result is True


def test_alias_delete_no_name(base_app) -> None:
    _out, err = run_cmd(base_app, "alias delete")
    assert "Either --all or alias name(s)" in err[0]
    assert base_app.last_result is False


def test_multiple_aliases(base_app) -> None:
    alias1 = "h1"
    alias2 = "h2"
    run_cmd(base_app, f"alias create {alias1} help")
    run_cmd(base_app, f"alias create {alias2} help -v")
    out, _err = run_cmd(base_app, alias1)
    verify_help_text(base_app, out)

    out, _err = run_cmd(base_app, alias2)
    verify_help_text(base_app, out)


def test_macro_no_subcommand(base_app) -> None:
    _out, err = run_cmd(base_app, "macro")
    assert "Usage: macro [-h]" in err[0]
    assert "Error: the following arguments are required: SUBCOMMAND" in err[1]


def test_macro_create(base_app) -> None:
    # Create the macro
    out, err = run_cmd(base_app, "macro create fake run_pyscript")
    assert out == normalize("Macro 'fake' created")
    assert base_app.last_result is True

    # Use the macro
    out, err = run_cmd(base_app, "fake")
    assert "the following arguments are required: script_path" in err[1]

    # See a list of macros
    out, err = run_cmd(base_app, "macro list")
    assert out == normalize("macro create fake run_pyscript")
    assert len(base_app.last_result) == len(base_app.macros)
    assert base_app.last_result["fake"] == "run_pyscript"

    # Look up the new macro
    out, err = run_cmd(base_app, "macro list fake")
    assert out == normalize("macro create fake run_pyscript")
    assert len(base_app.last_result) == 1
    assert base_app.last_result["fake"] == "run_pyscript"

    # Overwrite macro
    out, err = run_cmd(base_app, "macro create fake help")
    assert out == normalize("Macro 'fake' overwritten")
    assert base_app.last_result is True

    # Look up the updated macro
    out, err = run_cmd(base_app, "macro list fake")
    assert out == normalize("macro create fake help")
    assert len(base_app.last_result) == 1
    assert base_app.last_result["fake"] == "help"


def test_macro_create_with_quoted_tokens(base_app) -> None:
    """Demonstrate that quotes in macro value will be preserved"""
    macro_name = "fake"
    macro_command = 'help ">" "out file.txt" ";"'
    create_command = f"macro create {macro_name} {macro_command}"

    # Create the macro
    out, _err = run_cmd(base_app, create_command)
    assert out == normalize("Macro 'fake' created")

    # Look up the new macro and verify all quotes are preserved
    out, _err = run_cmd(base_app, "macro list fake")
    assert out == normalize(create_command)
    assert len(base_app.last_result) == 1
    assert base_app.last_result[macro_name] == macro_command


@pytest.mark.parametrize("macro_name", invalid_command_name)
def test_macro_create_invalid_name(base_app, macro_name) -> None:
    _out, err = run_cmd(base_app, f"macro create {macro_name} help")
    assert "Invalid macro name" in err[0]
    assert base_app.last_result is False


def test_macro_create_with_command_name(base_app) -> None:
    _out, err = run_cmd(base_app, "macro create help stuff")
    assert "Macro cannot have the same name as a command" in err[0]
    assert base_app.last_result is False


def test_macro_create_with_alias_name(base_app) -> None:
    macro = "my_macro"
    run_cmd(base_app, f"alias create {macro} help")
    _out, err = run_cmd(base_app, f"macro create {macro} help")
    assert "Macro cannot have the same name as an alias" in err[0]
    assert base_app.last_result is False


def test_macro_create_with_args(base_app) -> None:
    # Create the macro
    out, _err = run_cmd(base_app, "macro create fake {1} {2}")
    assert out == normalize("Macro 'fake' created")

    # Run the macro
    out, _err = run_cmd(base_app, "fake help -v")
    verify_help_text(base_app, out)


def test_macro_create_with_escaped_args(base_app) -> None:
    # Create the macro
    out, err = run_cmd(base_app, "macro create fake help {{1}}")
    assert out == normalize("Macro 'fake' created")

    # Run the macro
    out, err = run_cmd(base_app, "fake")
    assert err[0].startswith("No help on {1}")


def test_macro_escaped_arg_after_normal_arg(base_app) -> None:
    # Create a macro with a normal argument followed by an escaped one
    out, _err = run_cmd(base_app, 'macro create fake {1} "{{1}}"')
    assert out == normalize("Macro 'fake' created")

    # The normal argument resolves and the escaped one becomes a literal {1}
    _out, err = run_cmd(base_app, "fake help")
    assert err[0].startswith("No help on {1}")


def test_macro_usage_with_missing_args(base_app) -> None:
    # Create the macro
    out, err = run_cmd(base_app, "macro create fake help {1} {2}")
    assert out == normalize("Macro 'fake' created")

    # Run the macro
    out, err = run_cmd(base_app, "fake arg1")
    assert "expects at least 2 arguments" in err[0]


def test_macro_usage_with_extra_args(base_app) -> None:
    # Create the macro
    out, _err = run_cmd(base_app, "macro create fake help {1}")
    assert out == normalize("Macro 'fake' created")

    # Run the macro
    out, _err = run_cmd(base_app, "fake alias create")
    assert "Usage: alias create" in out[0]


@pytest.mark.parametrize("kind", ["alias", "macro"])
@pytest.mark.parametrize(
    ("typed", "listed"),
    [
        ('ls "my dir"/*.txt', 'ls "my dir"/*.txt'),
        ("ls -- -x", "ls -- -x"),
        # Redirection and terminator tokens are listed as tokens of their own
        ('ls ">"out.txt', 'ls ">" out.txt'),
        ('ls "my dir"">>""my file"', 'ls "my dir" ">>" "my file"'),
        ('ls "|"wc', 'ls "|" wc'),
        ('ls ";"ls', 'ls ";" ls'),
        # Without the terminator, these would redirect the output of the create command
        ("ls a>=5;", "ls a>=5 ;"),
        ('ls a<>5 ">"out.txt;', 'ls a<>5 ">" out.txt ;'),
    ],
)
def test_alias_and_macro_as_typed(base_app, kind, typed, listed) -> None:
    """The value gets no whitespace which was not typed, and the command which 'list' prints creates it again."""
    values = base_app.aliases if kind == "alias" else base_app.macros
    run_cmd(base_app, f"{kind} create fake {typed}")
    value = values["fake"]

    out, _err = run_cmd(base_app, f"{kind} list fake")
    assert out == [f"{kind} create fake {listed}"]

    run_cmd(base_app, f"{kind} delete fake")
    run_cmd(base_app, out[0])
    assert values["fake"] == value


@pytest.mark.parametrize("kind", ["alias", "macro"])
def test_alias_and_macro_args_as_typed(base_app, monkeypatch, kind) -> None:
    """The arguments get no whitespace after a closing quote unless the user typed some."""
    run_cmd(base_app, f'{kind} create fake shell ls "my dir"/*.txt')

    shell_mock = mock.MagicMock(name="_run_shell_command")
    monkeypatch.setattr("cmd2.Cmd._run_shell_command", shell_mock)
    run_cmd(base_app, 'fake "other dir"/*.txt')
    shell_mock.assert_called_once_with('ls "my dir"/*.txt "other dir"/*.txt')


def test_nested_macro_usage(base_app) -> None:
    run_cmd(base_app, "macro create nested help")
    run_cmd(base_app, "macro create wrapper nested {1}")
    nested_out = run_cmd(base_app, "nested")
    help_out = run_cmd(base_app, "help")
    assert nested_out == help_out

    wrapper_out = run_cmd(base_app, "wrapper alias")
    help_alias_out = run_cmd(base_app, "help alias")

    assert wrapper_out == help_alias_out


def test_macro_create_with_missing_arg_nums(base_app) -> None:
    # Create the macro
    _out, err = run_cmd(base_app, "macro create fake help {1} {3}")
    assert "Not all numbers between 1 and 3" in err[0]
    assert base_app.last_result is False


def test_macro_create_with_invalid_arg_num(base_app) -> None:
    # Create the macro
    _out, err = run_cmd(base_app, "macro create fake help {1} {-1} {0}")
    assert "Argument numbers must be greater than 0" in err[0]
    assert base_app.last_result is False


def test_macro_create_with_unicode_numbered_arg(base_app) -> None:
    # Create the macro expecting 1 argument
    out, err = run_cmd(base_app, "macro create fake help {\N{ARABIC-INDIC DIGIT ONE}}")
    assert out == normalize("Macro 'fake' created")

    # Run the macro
    out, err = run_cmd(base_app, "fake")
    assert "expects at least 1 argument" in err[0]


def test_macro_create_with_missing_unicode_arg_nums(base_app) -> None:
    _out, err = run_cmd(base_app, "macro create fake help {1} {\N{ARABIC-INDIC DIGIT THREE}}")
    assert "Not all numbers between 1 and 3" in err[0]
    assert base_app.last_result is False


def test_macro_that_resolves_into_comment(base_app) -> None:
    # Create the macro
    out, err = run_cmd(base_app, "macro create fake {1} blah blah")
    assert out == normalize("Macro 'fake' created")

    # Use the macro
    out, err = run_cmd(base_app, "fake " + constants.COMMENT_CHAR)
    assert not out
    assert not err


def test_macro_list_invalid_macro(base_app) -> None:
    # Look up invalid macro
    _out, err = run_cmd(base_app, "macro list invalid")
    assert "Macro 'invalid' not found" in err[0]
    assert base_app.last_result == {}


def test_macro_delete(base_app) -> None:
    # Create an macro
    run_cmd(base_app, "macro create fake run_pyscript")

    # Delete the macro
    out, _err = run_cmd(base_app, "macro delete fake")
    assert out == normalize("Macro 'fake' deleted")
    assert base_app.last_result is True


def test_macro_delete_all(base_app) -> None:
    out, _err = run_cmd(base_app, "macro delete --all")
    assert out == normalize("All macros deleted")
    assert base_app.last_result is True


def test_macro_delete_non_existing(base_app) -> None:
    _out, err = run_cmd(base_app, "macro delete fake")
    assert "Macro 'fake' does not exist" in err[0]
    assert base_app.last_result is True


def test_macro_delete_no_name(base_app) -> None:
    _out, err = run_cmd(base_app, "macro delete")
    assert "Either --all or macro name(s)" in err[0]
    assert base_app.last_result is False


def test_multiple_macros(base_app) -> None:
    macro1 = "h1"
    macro2 = "h2"
    run_cmd(base_app, f"macro create {macro1} help")
    run_cmd(base_app, f"macro create {macro2} help -v")
    out, _err = run_cmd(base_app, macro1)
    verify_help_text(base_app, out)

    out2, _err2 = run_cmd(base_app, macro2)
    verify_help_text(base_app, out2)
    assert len(out2) > len(out)


def test_nonexistent_macro(base_app) -> None:
    from cmd2.parsing import (
        StatementParser,
    )

    exception = None

    try:
        base_app._resolve_macro(StatementParser().parse("fake"))
    except KeyError as e:
        exception = e

    assert exception is not None


@pytest.mark.parametrize(
    # The line of text and whether to continue prompting to finish a multiline command.
    ("line", "should_continue"),
    [
        # Empty lines
        ("", False),
        ("   ", False),
        # Single-line commands
        ("help", False),
        ("help alias", False),
        # Multi-line commands
        ("orate", True),
        ("orate;", False),
        ("orate\n", False),
        ("orate\narg", True),
        ("orate\narg;", False),
        ("orate\narg\n", False),
        # Single-line macros
        ("single_mac", False),  # macro resolution error returns False (no arg passed)
        ("single_mac arg", False),
        # Multi-line macros
        ("multi_mac", False),  # macro resolution error returns False (no arg passed)
        ("multi_mac arg", True),
        ("multi_mac arg;", False),
        ("multi_mac arg\n", False),
        ("multi_mac\narg", True),
        ("multi_mac\narg;", False),
        ("multi_mac\narg\n", False),
        # Nested multi-line macros
        ("wrapper_mac", False),  # macro resolution error returns False (no args passed)
        ("wrapper_mac arg", False),  # macro resolution error returns False (not enough args passed)
        ("wrapper_mac arg arg2", True),
        ("wrapper_mac arg\narg2;", False),
    ],
)
def test_should_continue_multiline(multiline_app: MultilineApp, line: str, should_continue: bool) -> None:
    mock_buffer = mock.MagicMock()
    mock_buffer.text = line

    mock_app = mock.MagicMock()
    mock_app.current_buffer = mock_buffer

    run_cmd(multiline_app, "macro create single_mac help {1}")
    run_cmd(multiline_app, "macro create multi_mac orate {1}")
    run_cmd(multiline_app, "macro create wrapper_mac multi_mac {1} {2}")

    with mock.patch("cmd2.cmd2.get_app", return_value=mock_app):
        assert multiline_app._should_continue_multiline() is should_continue


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_perror_style(base_app, capsys) -> None:
    msg = "testing..."
    base_app.perror(msg)
    _out, err = capsys.readouterr()
    assert err == "\x1b[91mtesting...\x1b[0m\n"


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_perror_no_style(base_app, capsys) -> None:
    msg = "testing..."
    end = "\n"
    base_app.perror(msg, style=None)
    _out, err = capsys.readouterr()
    assert err == msg + end


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_psuccess(outsim_app) -> None:
    msg = "testing..."
    end = "\n"
    outsim_app.psuccess(msg)

    expected = su.stylize(msg + end, style=Cmd2Style.SUCCESS)
    assert outsim_app.stdout.getvalue() == expected


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_pwarning(base_app, capsys) -> None:
    msg = "testing..."
    end = "\n"
    base_app.pwarning(msg)

    expected = su.stylize(msg + end, style=Cmd2Style.WARNING)
    _out, err = capsys.readouterr()
    assert err == expected


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_pexcept_style(base_app, capsys) -> None:
    msg = Exception("testing...")

    base_app.pexcept(msg)
    _out, err = capsys.readouterr()
    expected = su.stylize("Exception: ", style="traceback.exc_type")
    assert err.startswith(expected)


@with_ansi_style(ru.AllowStyle.NEVER)
def test_pexcept_no_style(base_app, capsys) -> None:
    msg = Exception("testing...")

    base_app.pexcept(msg)
    _out, err = capsys.readouterr()
    assert err.startswith("Exception: testing...")


@pytest.mark.parametrize("chop", [True, False])
def test_ppaged_with_pager(outsim_app, monkeypatch, chop) -> None:
    """Force ppaged() to run the pager by mocking an actual terminal state."""

    # Make it look like we're in a terminal
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)

    stdout_mock = mock.MagicMock()
    stdout_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdout", stdout_mock)

    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")

    # This will force ppaged to call Popen to run a pager
    popen_mock = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", popen_mock)
    outsim_app.ppaged("Test", chop=chop)

    # Verify the correct pager was run
    expected_cmd = outsim_app.pager_chop if chop else outsim_app.pager
    assert len(popen_mock.call_args_list) == 1
    assert expected_cmd == popen_mock.call_args_list[0].args[0]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows more.exe behavior")
@pytest.mark.parametrize("chop", [False, True])
def test_ppaged_preserves_unicode_with_windows_more(outsim_app, monkeypatch, chop) -> None:
    """Windows more can exit successfully without printing the Unicode text."""
    monkeypatch.setattr(outsim_app, "stdin", mock.MagicMock())
    stdout = mock.MagicMock()
    monkeypatch.setattr(outsim_app, "stdout", stdout)
    monkeypatch.setattr(outsim_app, "pager", "more")
    monkeypatch.setattr(outsim_app, "pager_chop", "more")
    popen = mock.MagicMock()
    monkeypatch.setattr("subprocess.Popen", popen)

    text = "\u6f22" * 100 + " END"
    outsim_app.ppaged(text, chop=chop)

    popen.assert_not_called()
    assert text in "".join(call.args[0] for call in stdout.write.call_args_list)


def test_ppaged_pages_utf8_in_a_utf8_console(outsim_app, monkeypatch) -> None:
    """As for a pipe: the pager gets UTF-8, and on Windows the console is UTF-8 until the pager has exited.

    A custom pager still receives UTF-8 on Windows.
    """
    monkeypatch.setattr(outsim_app, "pager", "custom-pager")
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)
    stdout_mock = mock.MagicMock()
    stdout_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdout", stdout_mock)
    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")
    events = []

    @contextlib.contextmanager
    def utf8_console():
        events.append("utf-8 console")
        try:
            yield
        finally:
            events.append("restored")

    monkeypatch.setattr("cmd2.utils._utf8_console", utf8_console)
    popen_mock = mock.MagicMock(name="Popen")
    popen_mock.side_effect = lambda *args, **kwargs: events.append("pager started") or popen_mock.return_value
    popen_mock.return_value.communicate.side_effect = lambda *args: events.append("pager exited")
    monkeypatch.setattr("subprocess.Popen", popen_mock)
    outsim_app.ppaged("box ─ smile \U0001f642")
    paged = popen_mock.return_value.communicate.call_args.args[0]
    assert "box ─ smile \U0001f642".encode() in paged
    assert events == ["utf-8 console", "pager started", "pager exited", "restored"]


@pytest.mark.parametrize(
    ("legacy_windows", "allow_style", "expect_ansi"),
    [
        (True, ru.AllowStyle.TERMINAL, False),
        (False, ru.AllowStyle.TERMINAL, True),
        (False, ru.AllowStyle.NEVER, False),
        (True, ru.AllowStyle.ALWAYS, False),
    ],
)
def test_ppaged_strips_style_only_on_legacy_windows(
    outsim_app,
    monkeypatch,
    legacy_windows: bool,
    allow_style: ru.AllowStyle,
    expect_ansi: bool,
) -> None:
    """An external pager on a legacy Windows console cannot interpret ANSI style sequences."""
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)
    stdout_mock = mock.MagicMock()
    stdout_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdout", stdout_mock)
    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")
    monkeypatch.setattr("rich.console.detect_legacy_windows", lambda: legacy_windows)
    monkeypatch.setattr(ru, "ALLOW_STYLE", allow_style)

    popen_mock = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", popen_mock)

    outsim_app.ppaged(
        su.stylize("row 0", Color.GREEN),
        "plain",
        Text("bold red", style="bold red"),
    )
    paged = popen_mock.return_value.communicate.call_args.args[0]
    if expect_ansi:
        assert paged == b"\x1b[32mrow 0\x1b[0m plain \x1b[1;31mbold red\x1b[0m\n"
    else:
        assert paged == b"row 0 plain bold red\n"


class FakeTerminal(io.TextIOWrapper):
    """A real file which says it is a terminal, so that a pager's shell can be given it to write to."""

    def isatty(self) -> bool:
        return True


@pytest.fixture
def paging_app(outsim_app, monkeypatch, tmp_path):
    """An application which will page, and whatever reaches its terminal."""
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)
    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")
    with FakeTerminal((tmp_path / "terminal").open("w+b"), encoding="utf-8") as terminal:
        monkeypatch.setattr(outsim_app, "stdout", terminal)

        def shown() -> str:
            terminal.flush()
            terminal.seek(0)
            return terminal.read()

        yield outsim_app, shown


def test_ppaged_windows_more_escapes_only_unencodable_characters(paging_app, monkeypatch) -> None:
    app, shown = paging_app
    app.stdout.reconfigure(encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "platform", "win32")
    app.pager = "more.com"

    app.ppaged("café 漢🙂 end")

    assert shown() == "café \\u6f22\\U0001f642 end\n"


@pytest.mark.parametrize("chop", [True, False])
def test_ppaged_shows_the_output_when_the_pager_cannot_be_run(paging_app, capfd, chop) -> None:
    """A pager which is not installed must not cost the user the output.

    The shell reports the missing program and exits. Nothing has been shown by then, and
    without the pager there is nobody else to show it.
    """
    app, shown = paging_app
    app.pager = app.pager_chop = "cmd2-no-such-pager-program --some-option"

    app.ppaged("first line\nsecond line", chop=chop)

    assert shown() == "first line\nsecond line\n"
    # The shell said why there was no pager.
    assert "cmd2-no-such-pager-program" in capfd.readouterr().err


def test_ppaged_without_a_pager_wraps_as_the_caller_asked(paging_app) -> None:
    """Chopping turns soft wrap on for a pager to scroll sideways. With no pager, the caller's choice stands."""
    app, shown = paging_app
    app.pager_chop = "cmd2-no-such-pager-program"

    app.ppaged("word " * 400, chop=True, soft_wrap=False)

    assert len(shown().splitlines()) > 1


def test_ppaged_does_not_repeat_output_after_a_pager_which_ran_and_failed(paging_app) -> None:
    """Only a pager which could not be started is made up for: one which ran has had the output."""
    app, shown = paging_app
    app.pager = f'"{sys.executable}" -c "import sys; sys.stdin.read(); sys.exit(1)"'

    app.ppaged("first line\nsecond line")

    assert shown() == ""


class RendersOnce:
    """A renderable which only has its lines to give the first time it is rendered."""

    def __init__(self, *lines: str) -> None:
        self._lines = iter(lines)

    def __rich_console__(self, console, options):
        yield from self._lines


def test_ppaged_does_not_try_again_a_pager_which_cannot_be_run(paging_app, capfd) -> None:
    """The shell says once that there is no such pager, not every time something is paged.

    From then on nothing is rendered for a pager either, only for poutput().
    """
    app, shown = paging_app
    app.pager = "cmd2-no-such-pager-program"

    app.ppaged("first")
    assert "cmd2-no-such-pager-program" in capfd.readouterr().err

    with mock.patch("subprocess.Popen") as popen_mock:
        app.ppaged(RendersOnce("second"))

    popen_mock.assert_not_called()
    assert capfd.readouterr().err == ""
    assert shown() == "first\nsecond\n"


def test_ppaged_tries_another_pager_after_one_which_cannot_be_run(paging_app) -> None:
    """Only the command which could not be run is given up on, so setting a pager which works is enough."""
    app, shown = paging_app
    app.pager = "cmd2-no-such-pager-program"
    app.ppaged("unpaged")

    app.pager = f'"{sys.executable}" -c "import sys; sys.stdout.write(sys.stdin.read().upper())"'
    app.ppaged("paged")

    assert shown() == "unpaged\nPAGED\n"


@pytest.mark.parametrize(
    ("platform", "command", "returncode", "found", "expected"),
    [
        pytest.param("linux", "less -RXF", 127, True, True, id="a POSIX shell found no such command"),
        pytest.param("linux", "less -RXF", 126, True, True, id="a POSIX shell could not execute it"),
        pytest.param("linux", "less -RXF", 1, False, False, id="a POSIX pager failed by itself"),
        pytest.param("linux", "less -RXF", 0, False, False, id="a POSIX pager succeeded"),
        pytest.param("win32", "less -RXF", 1, False, True, id="cmd.exe found no such command"),
        pytest.param("win32", '"C:\\Program Files\\less.exe" -R', 1, False, True, id="cmd.exe found no such quoted path"),
        pytest.param("win32", "more", 1, True, False, id="a Windows pager failed by itself"),
        pytest.param("win32", "less -RXF", 0, False, False, id="a Windows pager succeeded"),
        pytest.param("win32", 'less "unbalanced', 1, False, False, id="a Windows command which cannot be taken apart"),
        pytest.param("win32", "", 1, False, False, id="no Windows command at all"),
    ],
)
def test_pager_failed_to_start(monkeypatch, platform, command, returncode, found, expected) -> None:
    looked_for = []

    def which(program: str) -> str | None:
        looked_for.append(program)
        return program if found else None

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr("shutil.which", which)

    assert cmd2.Cmd._pager_failed_to_start(command, returncode) is expected
    # A quoted program is looked for by its name, not with its quotes.
    assert all(not program.startswith('"') for program in looked_for)


def test_ppaged_no_pager(outsim_app) -> None:
    """Since we're not in a fully-functional terminal, ppaged() will just call poutput()."""
    msg = "testing..."
    end = "\n"
    outsim_app.ppaged(msg)
    out = outsim_app.stdout.getvalue()
    assert out == msg + end


@pytest.mark.parametrize("pager", ["none needed", "cannot be run"])
def test_ppaged_prints_through_an_override_of_poutput_when_nothing_pages(request, monkeypatch, pager) -> None:
    """An application which formats or captures its output in poutput() still gets what ppaged() prints unpaged."""
    if pager == "none needed":
        app = request.getfixturevalue("outsim_app")
        shown = app.stdout.getvalue
    else:
        app, shown = request.getfixturevalue("paging_app")
        app.pager = "cmd2-no-such-pager-program"
    poutput = app.poutput
    printed = []

    def capture(*objects, **kwargs) -> None:
        printed.append(objects)
        poutput(*objects, **kwargs)

    monkeypatch.setattr(app, "poutput", capture)
    app.ppaged("testing...")
    assert printed == [("testing...",)]
    assert shown() == "testing...\n"


@pytest.mark.skipif(sys.platform.startswith("win"), reason="termios is not available on Windows")
@pytest.mark.parametrize("has_tcsetpgrp", [True, False])
def test_ppaged_terminal_restoration(outsim_app, monkeypatch, has_tcsetpgrp) -> None:
    """Test terminal restoration in ppaged() after pager exits."""
    # Make it look like we're in a terminal
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    stdin_mock.fileno.return_value = 0
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)

    stdout_mock = mock.MagicMock()
    stdout_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdout", stdout_mock)

    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")

    # Mock termios and signal since they are imported within the method
    termios_mock = mock.MagicMock()
    # The error attribute needs to be the actual exception for isinstance checks
    import termios

    termios_mock.error = termios.error
    monkeypatch.setitem(sys.modules, "termios", termios_mock)

    signal_mock = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "signal", signal_mock)

    # Mock os.tcsetpgrp and os.getpgrp
    if has_tcsetpgrp:
        monkeypatch.setattr(os, "tcsetpgrp", mock.Mock(), raising=False)
        monkeypatch.setattr(os, "getpgrp", mock.Mock(return_value=123), raising=False)
    else:
        monkeypatch.delattr(os, "tcsetpgrp", raising=False)

    # Mock subprocess.Popen
    popen_mock = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", popen_mock)

    # Set initial termios settings so the logic will run
    dummy_settings = ["dummy settings"]
    outsim_app._initial_termios_settings = dummy_settings

    # Call ppaged
    outsim_app.ppaged("Test")

    # Verify restoration logic
    if has_tcsetpgrp:
        os.tcsetpgrp.assert_called_once_with(0, 123)
        # SIGTTOU is blocked for this thread alone, not ignored for the whole process.
        signal_mock.pthread_sigmask.assert_any_call(signal_mock.SIG_BLOCK, {signal_mock.SIGTTOU})
        assert signal_mock.SIGTTOU not in [call.args[0] for call in signal_mock.signal.call_args_list]

    termios_mock.tcsetattr.assert_called_once_with(0, termios_mock.TCSANOW, dummy_settings)


@pytest.mark.skipif(sys.platform.startswith("win"), reason="termios is not available on Windows")
def test_ppaged_terminal_restoration_exceptions(outsim_app, monkeypatch) -> None:
    """Test that terminal restoration in ppaged() handles exceptions gracefully."""
    # Make it look like we're in a terminal
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    stdin_mock.fileno.return_value = 0
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)

    stdout_mock = mock.MagicMock()
    stdout_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdout", stdout_mock)

    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")

    # Mock termios and make it raise an error
    termios_mock = mock.MagicMock()
    import termios

    termios_mock.error = termios.error
    termios_mock.tcsetattr.side_effect = termios.error("Restoration failed")
    monkeypatch.setitem(sys.modules, "termios", termios_mock)

    monkeypatch.setitem(sys.modules, "signal", mock.MagicMock())

    # Mock os.tcsetpgrp and os.getpgrp to prevent OSError before tcsetattr
    monkeypatch.setattr(os, "tcsetpgrp", mock.Mock(), raising=False)
    monkeypatch.setattr(os, "getpgrp", mock.Mock(return_value=123), raising=False)

    # Mock subprocess.Popen
    popen_mock = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", popen_mock)

    # Set initial termios settings
    outsim_app._initial_termios_settings = ["dummy settings"]

    # Call ppaged - should not raise exception
    outsim_app.ppaged("Test")

    # Verify tcsetattr was attempted
    assert termios_mock.tcsetattr.called


@pytest.mark.skipif(sys.platform.startswith("win"), reason="termios is not available on Windows")
def test_ppaged_terminal_restoration_no_settings(outsim_app, monkeypatch) -> None:
    """Test that terminal restoration in ppaged() is skipped if no settings are saved."""
    # Make it look like we're in a terminal
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    stdin_mock.fileno.return_value = 0
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)

    stdout_mock = mock.MagicMock()
    stdout_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdout", stdout_mock)

    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")

    # Mock termios
    termios_mock = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "termios", termios_mock)

    # Mock subprocess.Popen
    popen_mock = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", popen_mock)

    # Ensure initial termios settings is None
    outsim_app._initial_termios_settings = None

    # Call ppaged
    outsim_app.ppaged("Test")

    # Verify tcsetattr was NOT called
    assert not termios_mock.tcsetattr.called


@pytest.mark.skipif(sys.platform.startswith("win"), reason="termios is not available on Windows")
def test_ppaged_terminal_restoration_oserror(outsim_app, monkeypatch) -> None:
    """Test that terminal restoration in ppaged() handles OSError gracefully."""
    # Make it look like we're in a terminal
    stdin_mock = mock.MagicMock()
    stdin_mock.isatty.return_value = True
    stdin_mock.fileno.return_value = 0
    monkeypatch.setattr(outsim_app, "stdin", stdin_mock)

    stdout_mock = mock.MagicMock()
    stdout_mock.isatty.return_value = True
    monkeypatch.setattr(outsim_app, "stdout", stdout_mock)

    if not sys.platform.startswith("win") and os.environ.get("TERM") is None:
        monkeypatch.setenv("TERM", "simulated")

    # Mock signal
    monkeypatch.setitem(sys.modules, "signal", mock.MagicMock())

    # Mock os.tcsetpgrp to raise OSError
    monkeypatch.setattr(os, "tcsetpgrp", mock.Mock(side_effect=OSError("Permission denied")), raising=False)
    monkeypatch.setattr(os, "getpgrp", mock.Mock(return_value=123), raising=False)

    # Mock termios
    termios_mock = mock.MagicMock()
    import termios

    termios_mock.error = termios.error
    monkeypatch.setitem(sys.modules, "termios", termios_mock)

    # Mock subprocess.Popen
    popen_mock = mock.MagicMock(name="Popen")
    monkeypatch.setattr("subprocess.Popen", popen_mock)

    # Set initial termios settings
    outsim_app._initial_termios_settings = ["dummy settings"]

    # Call ppaged - should not raise exception
    outsim_app.ppaged("Test")

    # Verify tcsetpgrp was attempted and OSError was caught
    assert os.tcsetpgrp.called
    # tcsetattr should have been skipped due to OSError being raised before it
    assert not termios_mock.tcsetattr.called


def test_ppretty(base_app: cmd2.Cmd) -> None:
    # Mock the Pretty class and the print_to() method
    with mock.patch("cmd2.cmd2.Pretty") as mock_pretty, mock.patch.object(cmd2.Cmd, "print_to") as mock_print_to:
        # Set up the mock return value for Pretty
        mock_pretty_obj = mock.Mock()
        mock_pretty.return_value = mock_pretty_obj

        test_obj = {"key": "value"}

        # Call ppretty() with some custom arguments
        base_app.ppretty(
            test_obj,
            indent_size=2,
            max_depth=5,
            expand_all=True,
            end="\n\n",
        )

        # Verify Pretty was instantiated with the correct arguments
        mock_pretty.assert_called_once_with(
            test_obj,
            indent_size=2,
            indent_guides=True,
            max_length=None,
            max_string=None,
            max_depth=5,
            expand_all=True,
            overflow="ignore",
        )

        # Verify print_to() was called with the mock pretty object and soft_wrap=True
        # It should default to self.stdout when no file is provided
        mock_print_to.assert_called_once_with(
            base_app.stdout,
            mock_pretty_obj,
            soft_wrap=True,
            end="\n\n",
        )


def test_onecmd_raw_str_continue(outsim_app) -> None:
    line = "help"
    stop = outsim_app.onecmd(line)
    out = outsim_app.stdout.getvalue()
    assert not stop
    verify_help_text(outsim_app, out)


def test_onecmd_raw_str_quit(outsim_app) -> None:
    line = "quit"
    stop = outsim_app.onecmd(line)
    out = outsim_app.stdout.getvalue()
    assert stop
    assert out == ""


def test_onecmd_add_to_history(outsim_app) -> None:
    line = "help"
    saved_hist_len = len(outsim_app.history)

    # Allow command to be added to history
    outsim_app.onecmd(line, add_to_history=True)
    new_hist_len = len(outsim_app.history)
    assert new_hist_len == saved_hist_len + 1

    saved_hist_len = new_hist_len

    # Prevent command from being added to history
    outsim_app.onecmd(line, add_to_history=False)
    new_hist_len = len(outsim_app.history)
    assert new_hist_len == saved_hist_len


def test_get_all_commands(base_app) -> None:
    # Verify that the base app has the expected commands
    commands = base_app.get_all_commands()
    expected_commands = [
        "_eof",
        "_relative_run_script",
        "alias",
        "edit",
        "help",
        "history",
        "ipy",
        "macro",
        "py",
        "quit",
        "run_pyscript",
        "run_script",
        "set",
        "shell",
        "shortcuts",
    ]
    assert commands == expected_commands


def test_get_help_topics(base_app) -> None:
    # Verify that the base app has no additional help_foo methods
    custom_help = base_app.get_help_topics()
    assert len(custom_help) == 0


def test_get_help_topics_hidden() -> None:
    # Verify get_help_topics() filters out hidden commands
    class TestApp(cmd2.Cmd):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)

        def do_my_cmd(self, args) -> None:
            pass

        def help_my_cmd(self, args) -> None:
            pass

    app = TestApp()
    assert "my_cmd" in app.get_help_topics()

    app.hidden_commands.append("my_cmd")
    assert "my_cmd" not in app.get_help_topics()


class ReplWithExitCode(cmd2.Cmd):
    """Example cmd2 application where we can specify an exit code when existing."""

    def __init__(self) -> None:
        super().__init__(allow_cli_args=False)

    @cmd2.with_argument_list
    def do_exit(self, arg_list) -> bool:
        """Exit the application with an optional exit code.

        Usage:  exit [exit_code]
            Where:
                * exit_code - integer exit code to return to the shell
        """
        # If an argument was provided
        if arg_list:
            try:
                self.exit_code = int(arg_list[0])
            except ValueError:
                self.perror(f"{arg_list[0]} isn't a valid integer exit code")
                self.exit_code = 1

        # Return True to stop the command loop
        return True

    def postloop(self) -> None:
        """Hook method executed once when the cmdloop() method is about to return."""
        self.poutput(f"exiting with code: {self.exit_code}")


@pytest.fixture
def exit_code_repl():
    app = ReplWithExitCode()
    app.stdout = utils.StdSim(app.stdout)
    return app


def test_exit_code_default(exit_code_repl, monkeypatch) -> None:
    app = exit_code_repl

    read_command_mock = mock.MagicMock(name="_read_command_line", return_value="exit")
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    expected = "exiting with code: 0\n"

    # Run the command loop
    app.cmdloop()
    out = app.stdout.getvalue()
    assert out == expected


def test_exit_code_nonzero(exit_code_repl, monkeypatch) -> None:
    app = exit_code_repl

    read_input_mock = mock.MagicMock(name="_read_command_line", return_value="exit 23")
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_input_mock)

    expected = "exiting with code: 23\n"

    # Run the command loop
    app.cmdloop()
    out = app.stdout.getvalue()
    assert out == expected


def cmdloop_signals() -> list[signal.Signals]:
    """The signals whose handlers cmdloop() replaces while it runs."""
    if sys.platform.startswith("win"):
        return [signal.SIGINT]
    return [signal.SIGINT, signal.SIGHUP, signal.SIGTERM]


def installed_handlers() -> dict[signal.Signals, Any]:
    return {signum: signal.getsignal(signum) for signum in cmdloop_signals()}


@pytest.fixture
def host_handlers() -> Iterator[dict[signal.Signals, Any]]:
    """Handlers of a program which calls cmdloop(), installed for the test and removed after it."""
    before = installed_handlers()
    handlers: dict[signal.Signals, Any] = {signum: lambda _signum, _frame: None for signum in cmdloop_signals()}
    for signum, handler in handlers.items():
        signal.signal(signum, handler)
    try:
        yield handlers
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


def test_cmdloop_keeps_its_signal_handlers_until_the_postloop_has_run(base_app, monkeypatch, host_handlers) -> None:
    """A signal which arrives during the postloop is still cmd2's to handle.

    Its handler for SIGHUP and SIGTERM exits, so that the persistent history is saved. The handlers of the program
    which called cmdloop() come back once the postloop has run.
    """
    monkeypatch.setattr("cmd2.Cmd._read_command_line", mock.MagicMock(return_value="quit"))
    seen = {}

    def postloop_hook() -> None:
        seen["postloop hook"] = installed_handlers()

    def postloop() -> None:
        seen["postloop"] = installed_handlers()

    base_app.register_postloop_hook(postloop_hook)
    monkeypatch.setattr(base_app, "postloop", postloop)

    base_app.cmdloop()

    during_the_loop = {
        signum: base_app.sigint_handler if signum == signal.SIGINT else base_app.termination_signal_handler
        for signum in cmdloop_signals()
    }
    assert seen == {"postloop hook": during_the_loop, "postloop": during_the_loop}
    assert installed_handlers() == host_handlers


@pytest.mark.parametrize("failing", ["preloop hook", "preloop", "postloop hook", "postloop"])
def test_cmdloop_restores_signal_handlers_when_a_hook_fails(base_app, monkeypatch, host_handlers, failing) -> None:
    """cmd2's handlers must not outlive cmdloop() in the program which called it, however it ends."""
    monkeypatch.setattr("cmd2.Cmd._read_command_line", mock.MagicMock(return_value="quit"))

    def fail() -> None:
        raise RuntimeError(f"{failing} failed")

    if failing == "preloop hook":
        base_app.register_preloop_hook(fail)
    elif failing == "postloop hook":
        base_app.register_postloop_hook(fail)
    else:
        monkeypatch.setattr(base_app, failing, fail)

    with pytest.raises(RuntimeError, match=f"{failing} failed"):
        base_app.cmdloop()

    assert installed_handlers() == host_handlers


class AnsiApp(cmd2.Cmd):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

    def do_echo(self, args) -> None:
        self.poutput(args)
        self.perror(args)

    def do_echo_error(self, args) -> None:
        self.poutput(args, style=Cmd2Style.ERROR)
        self.perror(args)


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_ansi_pouterr_always_tty(mocker, capsys) -> None:
    app = AnsiApp()
    mocker.patch.object(app.stdout, "isatty", return_value=True)
    mocker.patch.object(sys.stderr, "isatty", return_value=True)

    expected_plain = "oopsie\n"
    expected_styled = su.stylize("oopsie\n", Cmd2Style.ERROR)

    app.onecmd_plus_hooks("echo_error oopsie")
    out, err = capsys.readouterr()
    assert out == expected_styled
    assert err == expected_styled

    app.onecmd_plus_hooks("echo oopsie")
    out, err = capsys.readouterr()
    assert out == expected_plain
    assert err == expected_styled


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_ansi_pouterr_always_notty(mocker, capsys) -> None:
    app = AnsiApp()
    mocker.patch.object(app.stdout, "isatty", return_value=False)
    mocker.patch.object(sys.stderr, "isatty", return_value=False)

    expected_plain = "oopsie\n"
    expected_styled = su.stylize("oopsie\n", Cmd2Style.ERROR)

    app.onecmd_plus_hooks("echo_error oopsie")
    out, err = capsys.readouterr()
    assert out == expected_styled
    assert err == expected_styled

    app.onecmd_plus_hooks("echo oopsie")
    out, err = capsys.readouterr()
    assert out == expected_plain
    assert err == expected_styled


@with_ansi_style(ru.AllowStyle.TERMINAL)
def test_ansi_terminal_tty(mocker, capsys) -> None:
    app = AnsiApp()
    mocker.patch.object(app.stdout, "isatty", return_value=True)
    mocker.patch.object(sys.stderr, "isatty", return_value=True)

    expected_plain = "oopsie\n"
    expected_styled = su.stylize("oopsie\n", Cmd2Style.ERROR)

    app.onecmd_plus_hooks("echo_error oopsie")
    out, err = capsys.readouterr()
    assert out == expected_styled
    assert err == expected_styled

    app.onecmd_plus_hooks("echo oopsie")
    out, err = capsys.readouterr()
    assert out == expected_plain
    assert err == expected_styled


@with_ansi_style(ru.AllowStyle.TERMINAL)
def test_ansi_terminal_notty(mocker, capsys) -> None:
    app = AnsiApp()
    mocker.patch.object(app.stdout, "isatty", return_value=False)
    mocker.patch.object(sys.stderr, "isatty", return_value=False)

    app.onecmd_plus_hooks("echo_error oopsie")
    out, err = capsys.readouterr()
    assert out == err == "oopsie\n"

    app.onecmd_plus_hooks("echo oopsie")
    out, err = capsys.readouterr()
    assert out == err == "oopsie\n"


@with_ansi_style(ru.AllowStyle.NEVER)
def test_ansi_never_tty(mocker, capsys) -> None:
    app = AnsiApp()
    mocker.patch.object(app.stdout, "isatty", return_value=True)
    mocker.patch.object(sys.stderr, "isatty", return_value=True)

    app.onecmd_plus_hooks("echo_error oopsie")
    out, err = capsys.readouterr()
    assert out == err == "oopsie\n"

    app.onecmd_plus_hooks("echo oopsie")
    out, err = capsys.readouterr()
    assert out == err == "oopsie\n"


@with_ansi_style(ru.AllowStyle.NEVER)
def test_ansi_never_notty(mocker, capsys) -> None:
    app = AnsiApp()
    mocker.patch.object(app.stdout, "isatty", return_value=False)
    mocker.patch.object(sys.stderr, "isatty", return_value=False)

    app.onecmd_plus_hooks("echo_error oopsie")
    out, err = capsys.readouterr()
    assert out == err == "oopsie\n"

    app.onecmd_plus_hooks("echo oopsie")
    out, err = capsys.readouterr()
    assert out == err == "oopsie\n"


class DisableCommandsApp(cmd2.Cmd):
    """Class for disabling commands"""

    DEFAULT_CATEGORY = "DisabledApp Commands"
    category_name = "Test Category"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

    @cmd2.with_category(category_name)
    def do_has_helper_func(self, arg) -> None:
        self.poutput("The real has_helper_func")

    def help_has_helper_func(self) -> None:
        self.poutput("Help for has_helper_func")

    def complete_has_helper_func(self, *args) -> Completions:
        return Completions.from_values(["result"])

    @cmd2.with_category(category_name)
    def do_has_no_helper_func(self, arg) -> None:
        """Help for has_no_helper_func"""
        self.poutput("The real has_no_helper_func")

    def do_is_not_decorated(self, arg) -> None:
        """This will be in the DEFAULT_CATEGORY."""
        self.poutput("The real is_not_decorated")

    @cmd2.with_argparser(cmd2.Cmd2ArgumentParser())
    def do_argparse_command(self, args) -> None:
        """Help for argparse_command"""


class DisableCommandSet(CommandSet[cmd2.Cmd]):
    """Test registering a command which is in a disabled category"""

    category_name = "CommandSet Test Category"
    DEFAULT_CATEGORY = "DisableCommandSet Commands"

    @cmd2.with_category(category_name)
    def do_new_command(self, arg) -> None:
        self._cmd.poutput("The real new_command")

    def do_cs_is_not_decorated(self, arg) -> None:
        """This will be in the DEFAULT_CATEGORY."""
        self._cmd.poutput("The real cs_is_not_decorated")


@pytest.fixture
def disable_commands_app() -> DisableCommandsApp:
    return DisableCommandsApp()


def test_disable_and_enable_category(disable_commands_app: DisableCommandsApp) -> None:
    ##########################################################################
    # Disable the category
    ##########################################################################
    message_to_print = "These commands are currently disabled"

    # Disable commands which are decorated with a category
    disable_commands_app.disable_category(disable_commands_app.category_name, message_to_print)

    # Disable commands in the default category
    disable_commands_app.disable_category(disable_commands_app.DEFAULT_CATEGORY, message_to_print)

    # Make sure all the commands and help on those commands displays the message
    out, err = run_cmd(disable_commands_app, "has_helper_func")
    assert err[0].startswith(message_to_print)

    out, err = run_cmd(disable_commands_app, "help has_helper_func")
    assert err[0].startswith(message_to_print)

    out, err = run_cmd(disable_commands_app, "has_no_helper_func")
    assert err[0].startswith(message_to_print)

    out, err = run_cmd(disable_commands_app, "help has_no_helper_func")
    assert err[0].startswith(message_to_print)

    out, err = run_cmd(disable_commands_app, "is_not_decorated")
    assert err[0].startswith(message_to_print)

    out, err = run_cmd(disable_commands_app, "help is_not_decorated")
    assert err[0].startswith(message_to_print)

    # Make sure neither function completes
    text = ""
    line = f"has_helper_func {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = disable_commands_app.complete(text, line, begidx, endidx)
    assert not completions

    text = ""
    line = f"has_no_helper_func {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = disable_commands_app.complete(text, line, begidx, endidx)
    assert not completions

    # Make sure both commands are invisible
    visible_commands = disable_commands_app.get_visible_commands()
    assert "has_helper_func" not in visible_commands
    assert "has_no_helper_func" not in visible_commands

    # Make sure get_help_topics() filters out disabled commands
    help_topics = disable_commands_app.get_help_topics()
    assert "has_helper_func" not in help_topics

    ##########################################################################
    # Enable the category
    ##########################################################################
    # Enable commands which are decorated with a category
    disable_commands_app.enable_category(disable_commands_app.category_name)

    # Enable commands in the default category
    disable_commands_app.enable_category(disable_commands_app.DEFAULT_CATEGORY)

    # Make sure all the commands and help on those commands are restored
    out, err = run_cmd(disable_commands_app, "has_helper_func")
    assert out[0] == "The real has_helper_func"

    out, err = run_cmd(disable_commands_app, "help has_helper_func")
    assert out[0] == "Help for has_helper_func"

    out, err = run_cmd(disable_commands_app, "has_no_helper_func")
    assert out[0] == "The real has_no_helper_func"

    out, err = run_cmd(disable_commands_app, "help has_no_helper_func")
    assert out[0] == "Help for has_no_helper_func"

    out, err = run_cmd(disable_commands_app, "is_not_decorated")
    assert out[0] == "The real is_not_decorated"

    # has_helper_func should complete now
    text = ""
    line = f"has_helper_func {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = disable_commands_app.complete(text, line, begidx, endidx)
    assert completions[0].text == "result"

    # has_no_helper_func had no completer originally, so there should be no results
    text = ""
    line = f"has_no_helper_func {text}"
    endidx = len(line)
    begidx = endidx - len(text)

    completions = disable_commands_app.complete(text, line, begidx, endidx)
    assert not completions

    # Make sure all commands are visible
    visible_commands = disable_commands_app.get_visible_commands()
    assert "has_helper_func" in visible_commands
    assert "has_no_helper_func" in visible_commands
    assert "is_not_decorated" in visible_commands

    # Make sure get_help_topics() contains our help function
    help_topics = disable_commands_app.get_help_topics()
    assert "has_helper_func" in help_topics


def test_enable_enabled_command(disable_commands_app) -> None:
    # Test enabling a command that is not disabled
    saved_len = len(disable_commands_app.disabled_commands)
    disable_commands_app.enable_command("has_helper_func")

    # The number of disabled commands should not have changed
    assert saved_len == len(disable_commands_app.disabled_commands)


def test_disable_fake_command(disable_commands_app) -> None:
    with pytest.raises(AttributeError):
        disable_commands_app.disable_command("fake", "fake message")


def test_disable_command_twice(disable_commands_app) -> None:
    saved_len = len(disable_commands_app.disabled_commands)
    message_to_print = "These commands are currently disabled"
    disable_commands_app.disable_command("has_helper_func", message_to_print)

    # The number of disabled commands should have increased one
    new_len = len(disable_commands_app.disabled_commands)
    assert saved_len == new_len - 1
    saved_len = new_len

    # Disable again and the length should not change
    disable_commands_app.disable_command("has_helper_func", message_to_print)
    new_len = len(disable_commands_app.disabled_commands)
    assert saved_len == new_len


def test_disabled_command_not_in_history(disable_commands_app) -> None:
    message_to_print = "These commands are currently disabled"
    disable_commands_app.disable_command("has_helper_func", message_to_print)

    saved_len = len(disable_commands_app.history)
    run_cmd(disable_commands_app, "has_helper_func")
    assert saved_len == len(disable_commands_app.history)


def test_get_parser_while_disabled(disable_commands_app: DisableCommandsApp) -> None:
    """Test that command_parsers can find a disabled command's parser."""
    # Get parser before disabling
    parser_before = disable_commands_app.command_parsers.get(disable_commands_app.do_argparse_command)
    assert parser_before is not None

    # Disable command
    disable_commands_app.disable_command("argparse_command", "Disabled")

    # Get parser after disabling
    parser_after = disable_commands_app.command_parsers.get(disable_commands_app.do_argparse_command)
    assert parser_after is not None
    assert parser_after is parser_before


def test_metadata_preservation_while_disabled(disable_commands_app: DisableCommandsApp) -> None:
    orig_cmd_func = disable_commands_app.do_has_helper_func
    orig_help = disable_commands_app.help_has_helper_func
    orig_complete = disable_commands_app.complete_has_helper_func

    disable_commands_app.disable_command("has_helper_func", "Disabled")

    # Names and qualnames should be preserved
    assert disable_commands_app.do_has_helper_func.__name__ == orig_cmd_func.__name__
    assert disable_commands_app.do_has_helper_func.__qualname__ == orig_cmd_func.__qualname__

    assert disable_commands_app.help_has_helper_func.__name__ == orig_help.__name__
    assert disable_commands_app.help_has_helper_func.__qualname__ == orig_help.__qualname__

    assert disable_commands_app.complete_has_helper_func.__name__ == orig_complete.__name__
    assert disable_commands_app.complete_has_helper_func.__qualname__ == orig_complete.__qualname__

    # Docstrings should be preserved
    assert disable_commands_app.do_has_helper_func.__doc__ == orig_cmd_func.__doc__
    assert disable_commands_app.help_has_helper_func.__doc__ == orig_help.__doc__
    assert disable_commands_app.complete_has_helper_func.__doc__ == orig_complete.__doc__


def test_disabled_completer_returns_empty(disable_commands_app: DisableCommandsApp) -> None:
    disable_commands_app.disable_command("has_helper_func", "Disabled")
    completions = disable_commands_app.complete_has_helper_func("", "has_helper_func ", 16, 16)
    assert len(completions) == 0


def test_disabled_message_command_name(disable_commands_app: DisableCommandsApp) -> None:
    message_to_print = f"{COMMAND_NAME} is currently disabled"
    disable_commands_app.disable_command("has_helper_func", message_to_print)

    _out, err = run_cmd(disable_commands_app, "has_helper_func")
    assert err[0].startswith("has_helper_func is currently disabled")


def test_help_argparse_command_while_disabled(disable_commands_app: DisableCommandsApp) -> None:
    message_to_print = "This command is disabled"
    disable_commands_app.disable_command("argparse_command", message_to_print)

    # help <command> should show the disabled message
    _out, err = run_cmd(disable_commands_app, "help argparse_command")
    assert err[0].startswith(message_to_print)

    # Re-enabling should restore the real help
    disable_commands_app.enable_command("argparse_command")
    out, _err = run_cmd(disable_commands_app, "help argparse_command")
    assert "Usage: argparse_command" in out[0]


def test_help_disabled_no_help_func(base_app: cmd2.Cmd) -> None:
    from cmd2.cmd2 import DisabledCommand

    # Intentionally bypass disable_command() to test the fallback in do_help()
    command = "quit"
    command_func = base_app.get_command_func(command)
    assert command_func is not None
    base_app.disabled_commands[command] = DisabledCommand(command_func=command_func, help_func=None, completer_func=None)

    _out, err = run_cmd(base_app, f"help {command}")
    assert err[0].startswith(f"{command} is currently disabled.")


def test_register_command_in_enabled_category(disable_commands_app) -> None:
    # Enable commands which are decorated with a category
    disable_commands_app.enable_category(DisableCommandSet.category_name)

    # Enable commands in the default category
    disable_commands_app.enable_category(DisableCommandSet.DEFAULT_CATEGORY)

    cs = DisableCommandSet()
    disable_commands_app.register_command_set(cs)

    out, _err = run_cmd(disable_commands_app, "new_command")
    assert out[0] == "The real new_command"

    out, _err = run_cmd(disable_commands_app, "cs_is_not_decorated")
    assert out[0] == "The real cs_is_not_decorated"


def test_register_command_in_disabled_category(disable_commands_app) -> None:
    message_to_print = "CommandSet function is disabled"

    # Disable commands which are decorated with a category
    disable_commands_app.disable_category(DisableCommandSet.category_name, message_to_print)

    # Disable commands in the default category
    disable_commands_app.disable_category(DisableCommandSet.DEFAULT_CATEGORY, message_to_print)

    cs = DisableCommandSet()
    disable_commands_app.register_command_set(cs)

    _out, err = run_cmd(disable_commands_app, "new_command")
    assert err[0] == message_to_print

    _out, err = run_cmd(disable_commands_app, "cs_is_not_decorated")
    assert err[0] == message_to_print


def test_enable_enabled_category(disable_commands_app) -> None:
    # Test enabling a category that is not disabled
    saved_len = len(disable_commands_app.disabled_categories)
    disable_commands_app.enable_category("Test Category")

    # The number of disabled categories should not have changed
    assert saved_len == len(disable_commands_app.disabled_categories)


def test_disable_category_twice(disable_commands_app) -> None:
    saved_len = len(disable_commands_app.disabled_categories)
    message_to_print = "These commands are currently disabled"
    disable_commands_app.disable_category("Test Category", message_to_print)

    # The number of disabled categories should have increased one
    new_len = len(disable_commands_app.disabled_categories)
    assert saved_len == new_len - 1
    saved_len = new_len

    # Disable again and the length should not change
    disable_commands_app.disable_category("Test Category", message_to_print)
    new_len = len(disable_commands_app.disabled_categories)
    assert saved_len == new_len


@pytest.mark.parametrize("silence_startup_script", [True, False])
def test_startup_script(request, capsys, silence_startup_script) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    startup_script = os.path.join(test_dir, ".cmd2rc")
    app = cmd2.Cmd(allow_cli_args=False, startup_script=startup_script, silence_startup_script=silence_startup_script)
    assert len(app._startup_commands) == 1
    app._startup_commands.append("quit")
    app.cmdloop()

    out, _err = capsys.readouterr()
    if silence_startup_script:
        assert not out
    else:
        assert out

    out, _err = run_cmd(app, "alias list")
    assert len(out) > 1
    assert "alias create ls" in out[0]


@pytest.mark.parametrize("startup_script", odd_file_names)
def test_startup_script_with_odd_file_names(startup_script) -> None:
    """Test file names with various patterns"""
    # Mock os.path.exists to trick cmd2 into adding this script to its startup commands
    saved_exists = os.path.exists
    os.path.exists = mock.MagicMock(name="exists", return_value=True)

    app = cmd2.Cmd(allow_cli_args=False, startup_script=startup_script)
    assert len(app._startup_commands) == 1
    assert app._startup_commands[0] == f"run_script {su.quote(os.path.abspath(startup_script))}"

    # Restore os.path.exists
    os.path.exists = saved_exists


def test_command_parser_retrieval(outsim_app: cmd2.Cmd) -> None:
    # Pass something that isn't a method
    not_a_method = "just a string"
    assert outsim_app.command_parsers.get(not_a_method) is None

    # Pass a non-command method
    assert outsim_app.command_parsers.get(outsim_app.__init__) is None

    # Pass an argparse-based function whose name is not that of a command
    @cmd2.with_argparser(cmd2.Cmd2ArgumentParser())
    def not_a_command(_: cmd2.Cmd, __: argparse.Namespace) -> None:
        """Do nothing."""

    assert outsim_app.command_parsers.get(not_a_command) is None


def test_command_synonym_parser() -> None:
    # Make sure a command synonym returns the same parser as what it aliases
    class SynonymApp(cmd2.cmd2.Cmd):
        do_synonym = cmd2.cmd2.Cmd.do_help

    app = SynonymApp()

    synonym_parser = app.command_parsers.get(app.do_synonym)
    help_parser = app.command_parsers.get(app.do_help)

    assert synonym_parser is not None
    assert synonym_parser is help_parser


def _generated_command(option: str) -> Callable[..., None]:
    """Return a command function which takes one option. All which this makes have the same qualified name."""
    parser = cmd2.Cmd2ArgumentParser()
    parser.add_argument(f"--{option}")

    @cmd2.with_argparser(parser)
    def do_generated(self: cmd2.Cmd, args: argparse.Namespace) -> None:
        self.poutput(f"{option} is {getattr(args, option)}")

    return do_generated


def test_commands_made_by_one_function_have_their_own_parsers() -> None:
    class GeneratedApp(cmd2.Cmd):
        do_paint = _generated_command("color")
        do_resize = _generated_command("width")

    app = GeneratedApp()
    assert run_cmd(app, "paint --color red") == (["color is red"], [])
    assert run_cmd(app, "resize --width 80") == (["width is 80"], [])

    # Removing the parser of one leaves the other's.
    paint_parser = app.command_parsers.get(app.do_paint)
    resize_parser = app.command_parsers.get(app.do_resize)
    app.command_parsers.remove(app.do_paint)
    assert app.command_parsers.get(app.do_paint) is not paint_parser
    assert app.command_parsers.get(app.do_resize) is resize_parser


def test_annotated_commands_made_by_one_function_have_their_own_parsers() -> None:
    def generate(value_type: type) -> Callable[..., None]:
        @cmd2.with_annotated
        def do_generated(self: cmd2.Cmd, value: value_type) -> None:
            self.poutput(repr(value))

        return do_generated

    class GeneratedApp(cmd2.Cmd):
        do_name = generate(str)
        do_resize = generate(int)

    app = GeneratedApp()
    assert run_cmd(app, "name 80") == (["'80'"], [])
    assert run_cmd(app, "resize 80") == (["80"], [])


def test_commands_decorated_with_the_same_parser_each_have_a_copy() -> None:
    shared_parser = cmd2.Cmd2ArgumentParser()

    class SharedApp(cmd2.Cmd):
        @cmd2.with_argparser(shared_parser)
        def do_start(self, _: argparse.Namespace) -> None:
            """Start it."""

        @cmd2.with_argparser(shared_parser)
        def do_stop(self, _: argparse.Namespace) -> None:
            """Stop it."""

    app = SharedApp()
    parsers = [app.command_parsers.get(command) for command in (app.do_start, app.do_stop)]
    assert [(parser.prog, parser.description) for parser in parsers] == [("start", "Start it."), ("stop", "Stop it.")]


def test_a_command_which_replaces_another_has_its_own_parser() -> None:
    app = cmd2.Cmd()
    for number in range(20):  # enough for one to be created where another which is gone was in memory
        app.do_generated = MethodType(_generated_command(f"option_{number}"), app)
        assert run_cmd(app, f"generated --option_{number} x") == ([f"option_{number} is x"], [])


def test_command_parsers_contains() -> None:
    class SampleApp(cmd2.Cmd):
        def do_non_argparse(self, args: str) -> None:
            """Plain command without an argparse decorator."""

    app = SampleApp()

    # Argparse-based command returns True
    assert app.do_help in app.command_parsers

    # Non-argparse command returns False
    assert app.do_non_argparse not in app.command_parsers


def test_custom_completekey_ctrl_k():
    from prompt_toolkit.keys import Keys

    # Test setting a custom completekey to <CTRL> + K
    # In prompt_toolkit, this is 'c-k'
    app = cmd2.Cmd(completekey="c-k")

    assert app.main_session.key_bindings is not None

    # Check that we have a binding for c-k (Keys.ControlK)
    found = False
    for binding in app.main_session.key_bindings.bindings:
        # binding.keys is a tuple of keys
        if binding.keys == (Keys.ControlK,):
            found = True
            break

    assert found, "Could not find binding for 'c-k' (Keys.ControlK) in session key bindings"


def test_application_is_freed_once_nothing_refers_to_it() -> None:
    """prompt-toolkit keeps every filter which one of its own is combined with, for as long as the process runs.

    A filter of the application's refers to the application. Were it kept, the application would be too, with its
    parsers, history and session. A process which makes many applications, as the tests do, would only grow.
    """
    app = cmd2.Cmd(allow_cli_args=False)
    freed = weakref.ref(app)
    del app
    gc.collect()
    assert freed() is None


def test_completekey_empty_string() -> None:
    # Test that an empty string for completekey defaults to DEFAULT_COMPLETEKEY

    with mock.patch("cmd2.Cmd._create_main_session", autospec=True) as create_session_mock:
        create_session_mock.return_value = mock.MagicMock(spec=PromptSession)

        app = cmd2.Cmd(completekey="")
        create_session_mock.assert_called_once()
        _, kwargs = create_session_mock.call_args
        assert kwargs["completekey"] == app.DEFAULT_COMPLETEKEY


def test_create_main_session_exception(monkeypatch):
    # Mock PromptSession to raise ValueError on first call, then succeed
    valid_session_mock = mock.MagicMock(spec=PromptSession)
    mock_session = mock.MagicMock(side_effect=[ValueError, valid_session_mock])
    monkeypatch.setattr("cmd2.cmd2.PromptSession", mock_session)

    # Mock isatty to ensure we enter the try block
    with (
        mock.patch("sys.stdin.isatty", return_value=True),
        mock.patch("sys.stdout.isatty", return_value=True),
    ):
        cmd2.Cmd()

    # Check that fallback to DummyInput/Output happened
    assert mock_session.call_count == 2

    # Check args of second call
    call_args = mock_session.call_args_list[1]
    kwargs = call_args[1]
    assert isinstance(kwargs["input"], DummyInput)
    assert isinstance(kwargs["output"], DummyOutput)


@pytest.mark.skipif(
    not sys.platform.startswith("win"),
    reason="This tests how app.pager is set when running on Windows.",
)
def test_pager_on_windows(monkeypatch):
    app = cmd2.Cmd()
    assert app.pager == "more"
    assert app.pager_chop == "more"


@pytest.mark.skipif(
    not sys.platform.startswith("win"),
    reason="This tests how Cmd._complete_users() behaves on Windows.",
)
def test_path_complete_users_windows(monkeypatch, base_app):
    # Mock os.path.expanduser and isdir
    monkeypatch.setattr("os.path.expanduser", lambda p: "/home/user" if p == "~user" else p)
    monkeypatch.setattr("os.path.isdir", lambda p: p == "/home/user")

    matches = base_app.path_complete("~user", "cmd ~user", 0, 9)
    # Should contain ~user/ (or ~user\ depending on sep)
    # Since we didn't mock os.path.sep, it will use system separator.
    expected = "~user" + os.path.sep
    assert expected in matches


def test_main_session_defaults(base_app: cmd2.Cmd) -> None:
    """Verify default configuration of the main PromptSession."""
    assert base_app.main_session.complete_style == CompleteStyle.MULTI_COLUMN
    assert base_app.main_session.complete_while_typing is False
    assert base_app.main_session.enable_suspend is True


def test_refresh_interval() -> None:
    # Test default value
    default_app = cmd2.Cmd()
    assert default_app.main_session.refresh_interval == 0.0

    # Test custom value
    custom_app = cmd2.Cmd(refresh_interval=5.0)
    assert custom_app.main_session.refresh_interval == 5.0


def test_enable_bottom_toolbar() -> None:
    # Test default
    default_app = cmd2.Cmd()
    assert default_app.main_session.bottom_toolbar is None

    # Test True
    custom_app = cmd2.Cmd(enable_bottom_toolbar=True)
    assert custom_app.main_session.bottom_toolbar == custom_app.get_bottom_toolbar

    # Test False
    custom_app = cmd2.Cmd(enable_bottom_toolbar=False)
    assert custom_app.main_session.bottom_toolbar is None


def test_enable_rprompt() -> None:
    # Test default
    default_app = cmd2.Cmd()
    assert default_app.main_session.rprompt is None

    # Test True
    custom_app = cmd2.Cmd(enable_rprompt=True)
    assert custom_app.main_session.rprompt == custom_app.get_rprompt

    # Test False
    custom_app = cmd2.Cmd(enable_rprompt=False)
    assert custom_app.main_session.rprompt is None


def test_rprompt_is_not_drawn_into_the_committed_line() -> None:
    """The right prompt belongs to the live prompt line, not to the scrollback.

    prompt-toolkit renders the right prompt as a Float with no ``~is_done`` filter,
    unlike its bottom toolbar container, so by default it is part of the final frame
    that gets committed to the terminal. That left a copy of the right prompt beside
    every accepted command line in the scrollback.
    """
    drawn_while_done = []

    class RPromptApp(cmd2.Cmd):
        def get_rprompt(self):
            drawn_while_done.append(get_app().is_done)
            return [("", "RPROMPT")]

    output = DummyOutput()
    # Bind the ambient app session to this input and output. Without it, prompt-toolkit
    # builds a real one on demand for calls such as patch_stdout() in _read_raw_input(),
    # which needs a Windows console that CI does not provide.
    with create_pipe_input() as pipe_input, create_app_session(input=pipe_input, output=output):
        app = RPromptApp(allow_cli_args=False, enable_rprompt=True)
        app.main_session = PromptSession(
            input=pipe_input,
            output=output,
            rprompt=app.get_rprompt,
        )
        cmd2.cmd2.Cmd._hide_rprompt_when_done(app.main_session)
        pipe_input.send_text("hello\n")
        assert app._read_raw_input("(Cmd) ", app.main_session) == "hello"

    assert drawn_while_done, "the right prompt was never rendered at all"
    assert True not in drawn_while_done, "the right prompt was drawn into the committed final frame"


def test_get_bottom_toolbar(base_app: cmd2.Cmd) -> None:
    assert base_app.get_bottom_toolbar() is None


def test_get_rprompt(base_app: cmd2.Cmd) -> None:
    assert base_app.get_rprompt() is None


def test_multiline_complete_statement_keyboard_interrupt(multiline_app, monkeypatch):
    # Mock _read_command_line to raise KeyboardInterrupt
    read_command_mock = mock.MagicMock(name="_read_command_line", side_effect=KeyboardInterrupt)
    monkeypatch.setattr("cmd2.Cmd._read_command_line", read_command_mock)

    # Mock poutput to verify ^C is printed
    poutput_mock = mock.MagicMock(name="poutput")
    monkeypatch.setattr(multiline_app, "poutput", poutput_mock)

    with pytest.raises(exceptions.EmptyStatement):
        multiline_app._complete_statement("orate incomplete")

    poutput_mock.assert_called_with("^C")


def test_create_main_session_no_console_error(monkeypatch):
    from cmd2.cmd2 import NoConsoleScreenBufferError

    # Mock PromptSession to raise NoConsoleScreenBufferError on first call, then succeed
    valid_session_mock = mock.MagicMock(spec=PromptSession)
    mock_session = mock.MagicMock(side_effect=[NoConsoleScreenBufferError, valid_session_mock])
    monkeypatch.setattr("cmd2.cmd2.PromptSession", mock_session)

    # Mock isatty to ensure we enter the try block
    with (
        mock.patch("sys.stdin.isatty", return_value=True),
        mock.patch("sys.stdout.isatty", return_value=True),
    ):
        cmd2.Cmd()

    # Check that fallback to DummyInput/Output happened
    assert mock_session.call_count == 2

    # Check args of second call
    call_args = mock_session.call_args_list[1]
    kwargs = call_args[1]
    assert isinstance(kwargs["input"], DummyInput)
    assert isinstance(kwargs["output"], DummyOutput)


def test_create_main_session_with_custom_tty() -> None:
    # Create a mock stdin with says it's a TTY
    custom_stdin = mock.MagicMock(spec=io.TextIOWrapper)
    custom_stdin.isatty.return_value = True
    assert custom_stdin is not sys.stdin

    # Create a mock stdout with says it's a TTY
    custom_stdout = mock.MagicMock(spec=io.TextIOWrapper)
    custom_stdout.isatty.return_value = True
    assert custom_stdout is not sys.stdout

    # Check if the streams were wrapped
    with (
        mock.patch("cmd2.cmd2.create_input") as mock_create_input,
        mock.patch("cmd2.cmd2.create_output") as mock_create_output,
    ):
        app = cmd2.Cmd()
        app.stdin = custom_stdin
        app.stdout = custom_stdout
        app._create_main_session(
            auto_suggest=True,
            completekey=app.DEFAULT_COMPLETEKEY,
            enable_bottom_toolbar=False,
            enable_rprompt=False,
            complete_in_thread=False,
            refresh_interval=0.0,
        )

        mock_create_input.assert_called_once_with(stdin=custom_stdin)
        mock_create_output.assert_called_once_with(stdout=custom_stdout)


def test_create_main_session_stdin_non_tty() -> None:
    # Set up a mock for a non-TTY stdin stream
    mock_stdin = mock.MagicMock(spec=io.TextIOWrapper)
    mock_stdin.isatty.return_value = False

    app = cmd2.Cmd(stdin=mock_stdin)
    assert isinstance(app.main_session.input, DummyInput)
    assert isinstance(app.main_session.output, DummyOutput)


def test_create_main_session_stdout_non_tty() -> None:
    # Set up a mock for a non-TTY stdout stream
    mock_stdout = mock.MagicMock(spec=io.TextIOWrapper)
    mock_stdout.isatty.return_value = False

    app = cmd2.Cmd(stdout=mock_stdout)
    assert isinstance(app.main_session.input, DummyInput)
    assert isinstance(app.main_session.output, DummyOutput)


def test_no_console_screen_buffer_error_dummy():
    from cmd2.cmd2 import NoConsoleScreenBufferError

    # Check that it behaves like a normal exception
    err = NoConsoleScreenBufferError()
    assert isinstance(err, Exception)


def test_read_command_line_dynamic_prompt(base_app: cmd2.Cmd) -> None:
    """Test that _read_command_line uses a dynamic prompt when provided prompt matches app.prompt"""

    # Mock patch_stdout to prevent it from attempting to access the Windows
    # console buffer in a Windows test environment.
    with mock.patch("cmd2.cmd2.patch_stdout"):
        # Set input to something other than DummyInput so _read_raw_input()
        # will go down the TTY route.
        mock_session = mock.MagicMock()
        mock_session.input = mock.MagicMock()
        base_app.main_session = mock_session
        base_app._read_command_line(base_app.prompt)

        # Check that mock_prompt was called with a callable for the prompt
        args, _ = mock_session.prompt.call_args
        prompt_arg = args[0]
        assert callable(prompt_arg)

        # Verify the callable returns the expected ANSI formatted prompt
        from prompt_toolkit.formatted_text import ANSI

        result = prompt_arg()
        assert isinstance(result, ANSI)
        assert result.value == ANSI(base_app.prompt).value


def test_read_input_history_isolation(base_app: cmd2.Cmd) -> None:
    local_history = ["secret_command", "another_command"]

    # Mock _read_raw_input to prevent actual blocking
    # We want to inspect the session object passed to it
    with mock.patch.object(base_app, "_read_raw_input") as mock_raw:
        mock_raw.return_value = "user_input"

        base_app.read_input("prompt> ", history=local_history)

        # Inspect the session used in the call
        args, _ = mock_raw.call_args
        passed_session = args[1]

        # Verify the session's history contains our list
        loaded_history = list(passed_session.history.load_history_strings())
        assert "secret_command" in loaded_history
        assert "another_command" in loaded_history

        # Verify the main app session was not touched
        # This is the crucial check for isolation
        main_history = base_app.main_session.history.get_strings()
        assert "secret_command" not in main_history


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_pre_prompt_running_loop(base_app):
    # Test that pre_prompt runs with a running event loop.
    import asyncio

    # Set up pipe input to feed data to prompt_toolkit
    with create_pipe_input() as pipe_input:
        # Create a new session with our pipe input because the input property is read-only
        base_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
            history=base_app.main_session.history,
            completer=base_app.main_session.completer,
        )

        loop_check = {"running": False}

        def my_pre_prompt():
            try:
                asyncio.get_running_loop()
                loop_check["running"] = True
            except RuntimeError:
                loop_check["running"] = False

        base_app.pre_prompt = my_pre_prompt

        # Feed input to exit prompt immediately
        pipe_input.send_text("foo\n")

        # Ensure self.session.prompt is used
        base_app._read_command_line("prompt> ")

        assert loop_check["running"]


def test_auto_suggest_true():
    """Test that auto_suggest=True initializes AutoSuggestFromHistory."""
    app = cmd2.Cmd(auto_suggest=True)
    assert isinstance(app.main_session.auto_suggest, AutoSuggestFromHistory)


def test_auto_suggest_false():
    """Test that auto_suggest=False does not initialize AutoSuggestFromHistory."""
    app = cmd2.Cmd(auto_suggest=False)
    assert app.main_session.auto_suggest is None


def test_auto_suggest_default():
    """Test that auto_suggest defaults to True."""
    app = cmd2.Cmd()
    assert isinstance(app.main_session.auto_suggest, AutoSuggestFromHistory)


def test_subcommand_attachment() -> None:
    import argparse

    class SubcmdApp(cmd2.Cmd):
        def __init__(self) -> None:
            super().__init__()

        root_parser = cmd2.Cmd2ArgumentParser()
        root_parser.add_subparsers()

        @cmd2.with_argparser(root_parser)
        def do_root(self, _args: argparse.Namespace) -> None:
            pass

    app = SubcmdApp()

    # Verify root exists and uses argparse
    root_parser = app.command_parsers.get(app.do_root)
    assert root_parser is not None

    # Attach child to root
    child_parser = cmd2.Cmd2ArgumentParser(prog="child")
    child_parser.add_subparsers()
    child_record = SubcommandRecord(name="child", command="root", parser=child_parser, help="child help")
    app.attach_subcommand(child_record)

    # Verify child was attached
    root_subparsers_action = root_parser.get_subparsers_action()
    assert "child" in root_subparsers_action._name_parser_map
    assert root_subparsers_action._name_parser_map["child"] is child_parser

    # Attach grandchild to child
    grandchild_parser = cmd2.Cmd2ArgumentParser(prog="grandchild")
    grandchild_record = SubcommandRecord(name="grandchild", command="root child", parser=grandchild_parser)
    app.attach_subcommand(grandchild_record)

    # Verify grandchild was attached
    child_subparsers_action = child_parser.get_subparsers_action()
    assert "grandchild" in child_subparsers_action._name_parser_map

    # Detach grandchild
    detached_grandchild_info = app.detach_subcommand("root child", "grandchild")
    assert detached_grandchild_info.parser is grandchild_parser
    assert "grandchild" not in child_subparsers_action._name_parser_map

    # Detach child
    detached_child_info = app.detach_subcommand("root", "child")
    assert detached_child_info.parser is child_parser
    assert "child" not in root_subparsers_action._name_parser_map


def test_subcommand_attachment_errors() -> None:
    class SubcmdErrorApp(cmd2.Cmd):
        def __init__(self) -> None:
            super().__init__()

        test_parser = cmd2.Cmd2ArgumentParser()
        test_parser.add_subparsers(required=True)

        @cmd2.with_argparser(test_parser)
        def do_test(self, _statement: cmd2.Statement) -> None:
            pass

        def do_no_argparse(self, _statement: cmd2.Statement) -> None:
            pass

    app = SubcmdErrorApp()

    # Test empty command
    sub_record = SubcommandRecord(name="sub", command="", parser=cmd2.Cmd2ArgumentParser())
    with pytest.raises(ValueError, match="Command path cannot be empty"):
        app.attach_subcommand(sub_record)

    # Test non-existent command
    nonexistent_record = SubcommandRecord(name="sub", command="fake", parser=cmd2.Cmd2ArgumentParser())
    with pytest.raises(ValueError, match="Root command 'fake' does not exist"):
        app.attach_subcommand(nonexistent_record)

    # Test command that doesn't use argparse
    no_argparse_record = SubcommandRecord(name="sub", command="no_argparse", parser=cmd2.Cmd2ArgumentParser())
    with pytest.raises(ValueError, match="Command 'no_argparse' does not use argparse"):
        app.attach_subcommand(no_argparse_record)

    # Test duplicate subcommand
    duplicate_record = SubcommandRecord(name="sub", command="test", parser=cmd2.Cmd2ArgumentParser())
    app.attach_subcommand(duplicate_record)
    with pytest.raises(ValueError, match="Subcommand 'sub' already exists for 'test'"):
        app.attach_subcommand(duplicate_record)


def test_detach_all_subcommands() -> None:
    import argparse

    class RefactorApp(cmd2.Cmd):
        def __init__(self) -> None:
            super().__init__()

        base_parser = cmd2.Cmd2ArgumentParser()
        base_parser.add_subparsers()

        @cmd2.with_argparser(base_parser)
        def do_base(self, _: argparse.Namespace) -> None:
            pass

    app = RefactorApp()

    child1 = cmd2.Cmd2ArgumentParser()
    child2 = cmd2.Cmd2ArgumentParser()

    child1_record = SubcommandRecord(name="child1", command="base", parser=child1)
    child2_record = SubcommandRecord(name="child2", command="base", parser=child2)

    app.attach_subcommand(child1_record)
    app.attach_subcommand(child2_record)

    removed = app.detach_all_subcommands("base")
    assert len(removed) == 2

    root_parser = cast(cmd2.Cmd2ArgumentParser, app.command_parsers.get(app.do_base))
    subparsers_action = root_parser.get_subparsers_action()
    assert not subparsers_action._name_parser_map


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_bracketed_paste_single_line(base_app) -> None:
    """Test pasting single line text without newlines."""
    with create_pipe_input() as pipe_input:
        base_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
            key_bindings=base_app.main_session.key_bindings,
            multiline=base_app.main_session.multiline,
        )

        pipe_input.send_text("\x1b[200~help\x1b[201~\n")
        line = base_app._read_command_line("prompt> ")
        assert line == "help"


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_bracketed_paste_multiple_commands(base_app) -> None:
    """Test pasting multiple lines with newlines."""
    with create_pipe_input() as pipe_input:
        base_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
            key_bindings=base_app.main_session.key_bindings,
            multiline=base_app.main_session.multiline,
        )

        pipe_input.send_text("\x1b[200~help\nhistory\n\x1b[201~")
        line1 = base_app._read_command_line("prompt> ")
        assert line1 == "help"
        line2 = base_app._read_command_line("prompt> ")
        assert line2 == "history"


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Don't have a real Windows console with how we are currently running tests in GitHub Actions",
)
def test_bracketed_paste_multiline_command(multiline_app) -> None:
    """Test pasting multiline command awaiting terminator."""
    with create_pipe_input() as pipe_input:
        multiline_app.main_session = PromptSession(
            input=pipe_input,
            output=DummyOutput(),
            key_bindings=multiline_app.main_session.key_bindings,
            multiline=multiline_app.main_session.multiline,
            prompt_continuation=multiline_app.main_session.prompt_continuation,
        )

        pipe_input.send_text("\x1b[200~orate line 1\nline 2;\nhelp\n\x1b[201~")
        line1 = multiline_app._read_command_line("prompt> ")
        assert line1 == "orate line 1\nline 2;"
        line2 = multiline_app._read_command_line("prompt> ")
        assert line2 == "help"


@pytest.mark.parametrize(("platform", "read_as"), [("win32", ["\U0001f680"]), ("linux", ["\ud83d", "\ude80"])])
def test_main_prompt_joins_surrogates_on_windows(base_app, monkeypatch, platform, read_as) -> None:
    """A Windows console sends an emoji as two halves, which the main prompt's input reads as one character."""

    class ConsoleInput(DummyInput):
        def read_keys(self) -> list[KeyPress]:
            return [KeyPress("\ud83d", "\ud83d"), KeyPress("\ude80", "\ude80")]

    for stream in (base_app.stdin, base_app.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: True)
    monkeypatch.setattr("cmd2.cmd2.create_input", lambda stdin: ConsoleInput())
    with create_app_session(input=ConsoleInput(), output=DummyOutput()):
        monkeypatch.setattr(sys, "platform", platform)
        session = base_app._create_main_session(
            auto_suggest=False,
            complete_in_thread=False,
            completekey="tab",
            enable_bottom_toolbar=False,
            enable_rprompt=False,
            refresh_interval=0.0,
        )
    assert [press.key for press in session.input.read_keys()] == read_as
