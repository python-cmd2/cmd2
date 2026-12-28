"""Cmd2 unit/functional testing"""

import gc
import importlib.metadata
import io
import os
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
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

#: CI's upgrade-candidate lane sets this to the exact prompt-toolkit version it installed, which
#: is newer than every qualified one. See ``scripts/prompt_toolkit_lanes.py``.
PROMPT_TOOLKIT_CANDIDATE_VARIABLE = "CMD2_PROMPT_TOOLKIT_CANDIDATE"


def prompt_toolkit_candidate() -> str | None:
    """The prompt-toolkit version this run qualifies as a candidate, if it is the candidate lane."""
    return os.environ.get(PROMPT_TOOLKIT_CANDIDATE_VARIABLE) or None


def pytest_configure(config: pytest.Config) -> None:
    """In the upgrade-candidate lane, check that the candidate is what this run tests.

    Reserved rendering refuses an unqualified prompt-toolkit, so the lane adds the candidate to
    the set in its own checkout first (``scripts/prompt_toolkit_lanes.py qualify-candidate``).
    Otherwise it would test the fallback and say nothing about the candidate. The edit is in the
    source rather than made here because the tests of job control start applications in
    processes of their own.
    """
    candidate = prompt_toolkit_candidate()
    if candidate is None:
        return
    installed = importlib.metadata.version("prompt_toolkit")
    if installed != candidate:
        raise pytest.UsageError(
            f"{PROMPT_TOOLKIT_CANDIDATE_VARIABLE} is {candidate}, but prompt-toolkit {installed} is installed"
        )
    from cmd2.toolbar.selection import QUALIFIED_PROMPT_TOOLKIT_VERSIONS

    if candidate not in QUALIFIED_PROMPT_TOOLKIT_VERSIONS:
        raise pytest.UsageError(
            f"prompt-toolkit {candidate} is not in the qualified set: run scripts/prompt_toolkit_lanes.py qualify-candidate first"
        )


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
    """Make cmd2's open(), os.fdopen() and TemporaryFile() default to cp1252, as they do on a non-UTF-8 Windows locale."""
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
    real_temporary_file = tempfile.TemporaryFile
    monkeypatch.setattr(
        cmd2.cmd2.tempfile, "TemporaryFile", lambda mode, encoding="cp1252": real_temporary_file(mode=mode, encoding=encoding)
    )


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


def interrupt_at(point: int | None, func: Callable[[], object], *, after: str | None = None) -> int:
    """Call func, and send a real Ctrl-C at one of the points where Python can act on one, counted from 1.

    Python runs a signal handler as a Python function is entered, or once a C function has returned. A profile function is
    called at the same points. The with statement of a lock written in C is no such point, though the profiler takes it
    for one: no handler runs between such a lock being taken and the block which gives it up.

    :param point: the point to send it at, or None to only count them
    :param func: what to call
    :param after: name of a function which has to return before points are counted, or None to count all of them
    :return: how many points there were
    """
    points = 0
    counting = after is None

    def profile(frame, event, arg) -> None:
        nonlocal points, counting
        if not counting:
            counting = event == "return" and frame.f_code.co_name == after
            return
        taken_by_with = event == "c_return" and arg.__name__ == "__enter__" and frame.f_code.co_name != "__enter__"
        if event not in ("call", "c_return") or taken_by_with:
            return
        points += 1
        if points == point:
            sys.setprofile(None)
            signal.raise_signal(signal.SIGINT)

    sys.setprofile(profile)
    try:
        func()
    finally:
        sys.setprofile(None)
    return points


@pytest.fixture
def short_pipe_start_wait(monkeypatch) -> None:
    """Wait less than the 0.2 seconds cmd2 does to see whether the process output is piped to ends as soon as it starts."""
    wait = subprocess.Popen.wait
    monkeypatch.setattr(
        subprocess.Popen, "wait", lambda proc, timeout=None: wait(proc, None if timeout is None else min(timeout, 0.02))
    )


def terminal_app(**session_kwargs):
    """Yield an application on a terminal of its own, the pipe which is that terminal's input, and what is written to it."""
    app = cmd2.Cmd(allow_cli_args=False)
    output = Terminal()
    app.stdout = output
    with create_pipe_input() as pipe:
        terminal = RecordingOutput(output)
        # Bind the ambient app session to this terminal. Without it, prompt-toolkit
        # builds a real one on demand for calls such as patch_stdout() in
        # _read_raw_input(), which needs a console that Windows CI does not provide.
        with create_app_session(input=pipe, output=terminal):
            app.main_session = PromptSession(input=pipe, output=terminal, **session_kwargs)
            # How long an Escape is held to see whether it begins another key, which is half a second otherwise. All of
            # a key is written to the pipe at once here.
            app.main_session.app.ttimeoutlen = 0.01
            yield app, pipe, output


@pytest.fixture
def toolbar_app():
    yield from terminal_app(bottom_toolbar="STATUS", refresh_interval=0.01)


@pytest.fixture
def plain_app():
    """An application on a terminal of its own which has no bottom toolbar."""
    yield from terminal_app()


class SessionServer:
    """The process that starts cmd2 on terminals of its own for the tests of job control: see tests/job_control_server.py."""

    def __init__(self) -> None:
        self._process: subprocess.Popen | None = None
        self._requests: socket.socket | None = None

    def start(self) -> socket.socket:
        """Start the process unless it runs already, without waiting for it. Return the socket to ask it for sessions."""
        if self._requests is None:
            self._requests, requests = socket.socketpair()
            tests = Path(__file__).resolve().parent
            with requests:
                self._process = subprocess.Popen(
                    [sys.executable, str(tests / "job_control_server.py"), str(requests.fileno())],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    env=dict(os.environ, PYTHONPATH=str(tests.parent)),
                    pass_fds=[requests.fileno()],
                )
        return self._requests

    def stop(self) -> None:
        """End the process, if it was started."""
        if self._requests is not None:
            self._requests.close()
        if self._process is not None:
            self._process.wait(10)


SESSION_SERVER = SessionServer()


@pytest.fixture(scope="session")
def session_server() -> Iterator[socket.socket]:
    """Return the socket that tests/job_control_server.py takes its requests from."""
    yield SESSION_SERVER.start()
    SESSION_SERVER.stop()


def uses_session_server(item: pytest.Item) -> bool:
    """Whether the test starts cmd2 on a terminal of its own."""
    return "session_server" in getattr(item, "fixturenames", ())


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Spread the tests of job control evenly among the others.

    Each starts several processes. Run together, as their place in one file has every worker do,
    they hold each other up and take several times as long.
    """
    spread = [item for item in items if uses_session_server(item)]
    others = [item for item in items if not uses_session_server(item)]
    step = len(others) // (len(spread) + 1)
    for position, item in enumerate(spread, start=1):
        others.insert(position * step + position - 1, item)
    items[:] = others


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> None:
    """Prepare for the tests, once they are collected and before the first one runs."""
    # Start the process that tests of job control need now, so that it is ready by their turn.
    # They are skipped on Windows, where it can't run.
    if sys.platform != "win32" and any(map(uses_session_server, session.items)):
        SESSION_SERVER.start()
    # What is loaded by now stays until the end. Leave it out of every later garbage collection, each of which would otherwise
    # look through all of it again, and hold up the test that happens to be running.
    gc.collect()
    gc.freeze()
