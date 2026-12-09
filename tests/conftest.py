"""Cmd2 unit/functional testing"""

import io
import os
import subprocess
import sys
from collections.abc import (
    Callable,
    Iterable,
)
from contextlib import redirect_stderr
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    ParamSpec,
    TextIO,
    TypeVar,
    cast,
)

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.shortcuts import PromptSession

import cmd2
from cmd2 import rich_utils as ru
from cmd2.utils import StdSim

# For type hinting decorators
P = ParamSpec("P")
T = TypeVar("T")


def verify_help_text(cmd_app: cmd2.Cmd, help_output: str | list[str], verbose_strings: list[str] | None = None) -> None:
    """This function verifies that all expected commands are present in the help text.

    :param cmd_app: instance of cmd2.Cmd
    :param help_output: output of help, either as a string or list of strings
    :param verbose_strings: optional list of verbose strings to search for
    """
    help_text = help_output if isinstance(help_output, str) else "".join(help_output)
    commands = cmd_app.get_visible_commands()
    for command in commands:
        assert command in help_text

    if verbose_strings:
        for verbose_string in verbose_strings:
            assert verbose_string in help_text


# Output from the shortcuts command with default built-in shortcuts
SHORTCUTS_TXT = """Shortcuts for other commands:
!: shell
?: help
@: run_script
@@: _relative_run_script
"""


def normalize(block: str) -> list[str]:
    """Normalize a block of text to perform comparison.

    Strip newlines from the very beginning and very end  Then split into separate lines and strip trailing whitespace
    from each line.
    """
    assert isinstance(block, str)
    block = block.strip("\n")
    return [line.rstrip() for line in block.splitlines()]


def make_exes(directory: Path, names: Iterable[str]) -> None:
    """Create an executable file in directory for each name."""
    for name in names:
        exe = directory / name
        exe.touch()
        exe.chmod(0o755)


def run_cmd(app: cmd2.Cmd, cmd: str) -> tuple[list[str], list[str]]:
    """Run the command in app and return what it writes to app.stdout and sys.stderr."""

    # This will be used to capture app.stdout
    copy_cmd_stdout = StdSim(cast(TextIO, app.stdout))

    # This will be used to capture sys.stderr
    copy_stderr = StdSim(sys.stderr)

    try:
        app.stdout = cast(TextIO, copy_cmd_stdout)
        with redirect_stderr(cast(TextIO, copy_stderr)):
            app.onecmd_plus_hooks(cmd)
    finally:
        app.stdout = cast(TextIO, copy_cmd_stdout.inner_stream)

    out = copy_cmd_stdout.getvalue()
    err = copy_stderr.getvalue()
    return normalize(out), normalize(err)


#: Environment variables that change how Rich and cmd2 render output. Left inherited,
#: they make unrelated tests fail depending on who runs the suite: NO_COLOR fails 15
#: tests, FORCE_COLOR and TTY_COMPATIBLE 53 each.
COLOR_ENVIRONMENT = ("NO_COLOR", "FORCE_COLOR", "TTY_COMPATIBLE", "TTY_INTERACTIVE")


@pytest.fixture(autouse=True)
def neutral_color_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Render output the same way regardless of the caller's environment.

    Tests that exercise these variables set them explicitly, which still works because
    a test's own monkeypatching runs after this fixture.
    """
    for name in COLOR_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


#: Environment variables through which the caller's terminal type reaches prompt-toolkit. A VT100
#: output that names no terminal type of its own reads TERM, and TERM=dumb, as Emacs shells set
#: it, or PROMPT_TOOLKIT_NO_CPR=1 turns off cursor position reports. Left inherited, TERM=dumb
#: fails 41 tests whose terminals model one that answers those reports.
TERMINAL_ENVIRONMENT = ("TERM", "PROMPT_TOOLKIT_NO_CPR")


@pytest.fixture(autouse=True)
def neutral_terminal_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model the same terminal regardless of the caller's environment, as CI does by leaving TERM unset.

    Tests of dumb or non-reporting terminals set these variables explicitly, or give their
    output its own terminal type, which still works because a test's own monkeypatching runs
    after this fixture.
    """
    for name in TERMINAL_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def fixed_terminal_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep wrapping independent of the caller's terminal and xdist worker environment.

    Clear explicit dimensions as well as fixing the OS query: Rich and argparse
    consult both. Individual tests can still override geometry with monkeypatch.
    """
    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.delenv("LINES", raising=False)
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((80, 24)))


@pytest.fixture(autouse=True)
def console_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep cmd2 from asking the Windows console a test is run in to process escape sequences.

    cmd2 asks when it makes a console for Rich, and the answer decides whether that is a legacy console.
    With output captured there is no console to ask. Run with -s in a console window there is one, and
    tests which have Rich take the console for a legacy one would depend on it, besides changing its mode.
    Tests which need an answer set one with monkeypatch, which still works because a test's own
    monkeypatching runs after this fixture.
    """
    monkeypatch.setattr(ru, "_windows_console_processes_escapes", lambda kernel32=None: False)


@pytest.fixture
def running_pipe_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise real pipe I/O without the failed-start detection delay.

    Successful-pipe tests need a running child, not a timed startup probe. Model
    that probe's timeout, but keep real unbounded waits so subprocess output and
    exit are still observed. Early-exit handling has its own deterministic test.
    """
    wait = subprocess.Popen.wait

    def wait_without_probe(process, timeout=None):
        if timeout is not None:
            raise subprocess.TimeoutExpired(process.args, timeout)
        return wait(process)

    monkeypatch.setattr(subprocess.Popen, "wait", wait_without_probe)


@pytest.fixture
def non_utf8_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make cmd2's open() and os.fdopen() default to cp1252, as they do on a non-UTF-8 Windows locale."""
    real_open = open
    real_fdopen = os.fdopen

    def open_cp1252(file, mode="r", *args, **kwargs):
        if "b" not in mode and not args:
            kwargs.setdefault("encoding", "cp1252")
        return real_open(file, mode, *args, **kwargs)

    def fdopen_cp1252(fd, mode="r", *args, **kwargs):
        if "b" not in mode and not args:
            kwargs.setdefault("encoding", "cp1252")
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(cmd2.cmd2, "open", open_cp1252, raising=False)
    monkeypatch.setattr(cmd2.cmd2.os, "fdopen", fdopen_cp1252)


@pytest.fixture
def base_app() -> cmd2.Cmd:
    return cmd2.Cmd(include_py=True, include_ipy=True)


def with_ansi_style(style: ru.AllowStyle) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Decorator which sets ru.ALLOW_STYLE before a function runs and restores it when it's done."""

    def arg_decorator(func: Callable[P, T]) -> Callable[P, T]:
        import functools

        @functools.wraps(func)
        def cmd_wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            old = ru.ALLOW_STYLE
            ru.ALLOW_STYLE = style
            try:
                retval = func(*args, **kwargs)
            finally:
                ru.ALLOW_STYLE = old
            return retval

        return cmd_wrapper

    return arg_decorator


# These are odd file names for testing quoting of them
odd_file_names = ["nothingweird", "has   spaces", '"is_double_quoted"', "'is_single_quoted'"]


if TYPE_CHECKING:
    _Base = cmd2.Cmd
else:
    _Base = object


class ExternalTestMixin(_Base):
    """A cmd2 plugin (mixin class) that exposes an interface to execute application commands from python"""

    def __init__(self, *args, **kwargs):
        """Initializes the ExternalTestMixin.

        This class is intended to be used in multiple inheritance alongside `cmd2.Cmd` for an application class.
        When doing this multiple inheritance, it is imperative that this mixin class come first.

        :type self: cmd2.Cmd
        :param args: arguments to pass to the superclass
        :param kwargs: keyword arguments to pass to the superclass
        """
        # code placed here runs before cmd2 initializes
        super().__init__(*args, **kwargs)
        if not isinstance(self, cmd2.Cmd):
            raise TypeError("The ExternalTestMixin class is intended to be used in multiple inheritance with cmd2.Cmd")
        # code placed here runs after cmd2 initializes
        self._pybridge = cmd2.py_bridge.PyBridge(self)

    def app_cmd(self, command: str, echo: bool | None = None) -> cmd2.CommandResult:
        """
        Run the application command

        :param command: The application command as it would be written on the cmd2 application prompt
        :param echo: Flag whether the command's output should be echoed to stdout/stderr
        :return: A CommandResult object that captures stdout, stderr, and the command's result object
        """
        try:
            self._in_py = True
            return self._pybridge(command, echo=echo)

        finally:
            self._in_py = False

    def fixture_setup(self):
        """Replicates the behavior of `cmdloop()` to prepare the application state for testing.

        This method runs all preloop hooks and the preloop method to ensure the
        application is in the correct state before running a test.

        :type self: cmd2.Cmd
        """

        for func in self._preloop_hooks:
            func()
        self.preloop()

    def fixture_teardown(self):
        """Replicates the behavior of `cmdloop()` to tear down the application after a test.

        This method runs all postloop hooks and the postloop method to clean up
        the application state and ensure test isolation.

        :type self: cmd2.Cmd
        """
        for func in self._postloop_hooks:
            func()
        self.postloop()


class WithCommandSets(ExternalTestMixin, cmd2.Cmd):
    """Class for testing custom help_* methods which override docstring help."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)


@pytest.fixture
def autoload_command_sets_app():
    return WithCommandSets(auto_load_commands=True)


@pytest.fixture
def manual_command_sets_app():
    return WithCommandSets(auto_load_commands=False)


class Terminal(io.StringIO):
    """An in-memory stream that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


class RecordingOutput(DummyOutput):
    """A prompt-toolkit output that records everything written to a Terminal."""

    def __init__(self, stream: Terminal) -> None:
        self.stdout = stream
        self.size = Size(rows=24, columns=80)

    def get_size(self) -> Size:
        return self.size

    def write(self, data: str) -> None:
        self.stdout.write(data)

    def write_raw(self, data: str) -> None:
        self.stdout.write(data)


@pytest.fixture
def toolbar_app():
    app = cmd2.Cmd(allow_cli_args=False)
    output = Terminal()
    app.stdout = output
    with create_pipe_input() as pipe:
        terminal = RecordingOutput(output)
        # Bind the ambient app session to this terminal. Without it, prompt-toolkit
        # builds a real one on demand for calls such as patch_stdout() in
        # _read_raw_input(), which needs a console that Windows CI does not provide.
        with create_app_session(input=pipe, output=terminal):
            app.main_session = PromptSession(
                input=pipe,
                output=terminal,
                bottom_toolbar="STATUS",
                refresh_interval=0.01,
            )
            yield app, pipe, output
