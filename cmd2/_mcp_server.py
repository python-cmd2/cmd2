"""Serve an application's help, read-only, over MCP on IPv4 loopback."""

from __future__ import annotations

import contextlib
import importlib
import itertools
import logging
import signal
import socket
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ._mcp_snapshot import (
    _NOT_BUILT,
    OUT_OF_DATE,
    DescriptionUnavailableError,
    Snapshot,
    UnknownCommandError,
    answer_help,
    build_snapshot,
    failed_snapshot,
    plain_text,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Generator
    from types import FrameType

    from .cmd2 import Cmd


HOST = "127.0.0.1"
LIBRARY_LOGGERS = ("uvicorn", "mcp")  # the top-level logger of each library the server uses
RECORDS_KEPT = 50
RECORDS_SHOWN = 5  # by mcp_status()

# What a client gives its model about this server.
INSTRUCTIONS = (
    "This server gives the help of an interactive command-line application which a person is using. It cannot run the "
    "application's commands. To help the person, answer with a command line for them to type. Call help with no command "
    "first, to see the commands, and with a command's name before giving its arguments. Do not make up a command or a value "
    "which the help does not show: if neither one command nor several together can do what the person asks, say so. An "
    "answer reflects the last time the commands could be described. If one begins by saying that the description is out of "
    "date, tell the person that the available commands may have changed."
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
        """Return the most recent library log records, oldest first."""
        self._handler.acquire()  # emit() appends under the same lock on the worker thread
        try:
            return list(self._handler.kept)
        finally:
            self._handler.release()


_shared_logging = _SharedLogging()  # one for the module


@contextlib.contextmanager
def _root_logger_left_alone() -> Generator[None, None, None]:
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
def _sigint_deferred() -> Generator[None, None, None]:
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
    """Format the time, thread name, level, and message of a log record."""
    when = time.strftime("%H:%M:%S", time.localtime(record.created))
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - a status never raises: logging's own handlers also catch whatever formatting raises
        message = str(record.msg)  # arguments which do not fit the format: the format, as it was logged
    return plain_text(f"{when} {record.threadName} {record.levelname}: {message}")


class _InProgress(threading.local):
    """How many calls of onecmd_plus_hooks() each thread is inside, not counting those outside its innermost cmdloop()."""

    commands = 0


class McpServer:
    """Own an application's current command snapshot and the worker that serves it."""

    MCP_START_TIMEOUT = 5.0  # seconds to wait for the server to begin serving
    MCP_STOP_TIMEOUT = 3.0  # seconds to wait for the worker to end
    MCP_SHUTDOWN_TIMEOUT = 2  # uvicorn's timeout_graceful_shutdown

    mcp_snapshot: Snapshot  # the latest; replaced whole, never changed
    mcp_port: int | None
    mcp_name: str
    mcp_leave_out: frozenset[str]  # commands which are never described
    mcp_build_error: str | None  # why the latest build failed as a whole; None once one has succeeded
    _mcp_loops: int  # calls of cmdloop() in progress
    _mcp_starting: bool  # from the start of the outermost cmdloop() until preloop() has returned: nothing is built
    _mcp_run: _Run | None  # the latest run of the server; it stays after it is stopped, to say what became of it

    def __init__(self, app: Cmd, *, port: int | None, name: str, leave_out: Collection[str]) -> None:
        """Configure the server and its initial, unpublished command description."""
        self._app = app
        # A failed or repeated start can stop its own run. The worker never takes this lock.
        self._lifecycle_lock = threading.RLock()
        self.active = False
        self.mcp_port = port
        self.mcp_name = name
        self.mcp_leave_out = frozenset((leave_out,)) if isinstance(leave_out, str) else frozenset(leave_out)
        self.mcp_snapshot = failed_snapshot(0, _NOT_BUILT)
        self.mcp_build_error = None
        self._in_progress = _InProgress()
        self._mcp_loops = 0
        self._mcp_starting = False
        self._mcp_run = None
        # The thread which runs the command loop, or else the one which started the server.
        self._command_thread = threading.get_ident()

    @contextlib.contextmanager
    def command_loop(self) -> Generator[None]:
        """Manage the listener for an outermost command loop, respecting manual ownership.

        A command may call cmdloop(). Such a loop publishes at its prompts and after its commands, as any other does.
        """
        commands, command_thread = self._in_progress.commands, self._command_thread
        outermost = self._mcp_loops == 0
        owns_server = outermost and not self.active
        self._mcp_loops += 1
        self._in_progress.commands = 0
        self._command_thread = threading.get_ident()
        try:
            if outermost:
                self._mcp_starting = True
            if owns_server:
                self._app.mcp_start()
            yield
        finally:
            self._mcp_loops -= 1
            self._command_thread = command_thread  # a server which that thread started outlives the loop
            self._in_progress.commands = commands  # those which this loop is inside
            if outermost:
                self._mcp_starting = False
            if owns_server:
                # Ctrl-C ends the wait for the server, not the application: cmdloop() has an exit code to return.
                try:
                    self._app.mcp_stop()
                except KeyboardInterrupt:
                    # It may have come before the server was told to stop. A second stop does only what is left to do.
                    with contextlib.suppress(KeyboardInterrupt):
                        self._app.mcp_stop()

    def preloop_finished(self) -> None:
        """Publish a snapshot after a loop's preloop hooks and intro: the initial one, if the loop is the outermost."""
        if self._mcp_loops == 1:
            self._mcp_starting = False
        self._mcp_rebuild()

    def mcp_start(self) -> None:
        """Start this server once any concurrent start or stop has finished."""
        with self._lifecycle_lock:
            self._mcp_start()

    def _mcp_start(self) -> None:
        """Build the first description, then serve it from a worker thread.

        When cmdloop() calls it, it does not build: cmdloop() builds the first description once preloop() has returned. Nor
        does it inside a command, whose end builds it. Until then, clients are told that there is no description yet.

        Does no more than build when mcp_port is None or this application is serving already. A start which fails is one
        warning, and the application carries on without a server: it never raises an Exception.

        Ctrl-C during a start is another matter. Before cmdloop() has installed cmd2's handler, nothing holds it off for
        long, so a KeyboardInterrupt can arise anywhere in a start. The start then undoes what it got done, through
        mcp_stop(), and raises the KeyboardInterrupt again, whether cmdloop() or the application called it; cmdloop()'s
        own mcp_stop() afterwards finds nothing left to do. While the start takes the logging, binds its socket and
        starts its worker, Ctrl-C is held off until the run has recorded what was taken, so that the undoing knows of it.
        """
        was_active = self.active
        self.active = True
        if self._mcp_loops == 0:
            self._command_thread = threading.get_ident()
        if not was_active:
            # What was served before the last stop may no longer be so.
            if self.mcp_snapshot.error != _NOT_BUILT:
                self.mcp_snapshot = failed_snapshot(self.mcp_snapshot.generation + 1, _NOT_BUILT)
            self.mcp_build_error = None
        try:
            self._mcp_rebuild()
        except KeyboardInterrupt:
            self.active = was_active
            raise
        if self.mcp_port is None or (self._mcp_run is not None and self._mcp_run.serving()):
            return
        if self._mcp_run is not None:
            # A run which is neither serving nor stopped (its worker ended by itself, perhaps with an error) may still hold
            # its socket. Undo it before it is replaced. A run which was stopped is replaced at once, while its worker, if
            # it has one still alive, finishes with that run alone.
            self.mcp_stop()
            self.active = True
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
                self._app.pwarning(run.problem)

    def _mcp_start_serving(self, run: _Run) -> None:
        """Take each step of a start in turn, recording in the run what it has done. Raise if the server is not serving."""
        try:
            # Check for the SDK v2 server API before acquiring the listener or modifying the library loggers.
            importlib.import_module("mcp.server.mcpserver")
            uvicorn = importlib.import_module("uvicorn")
        except ImportError as error:
            raise _NotServingError(
                f"the MCP SDK cannot be imported ({error}). Install it with pip install 'cmd2[mcp]'"
            ) from error
        # Each of the three steps which take something is held together with its recording in the run.
        with _sigint_deferred():
            run.take_logging()  # before anything of the server can log
        with _sigint_deferred():
            run.sock = socket.create_server((HOST, run.port))
            run.port = run.sock.getsockname()[1]  # the one the system chose, when 0 was asked for
            run.url = f"http://{HOST}:{run.port}/mcp"
        # Neither log_level nor access_log=False: each changes loggers which are not the server's to change.
        # Nor loop="auto": where uvloop is installed, uvicorn before 0.36 then makes it the event loop of the whole process.
        config = uvicorn.Config(
            self._mcp_asgi_app(), loop="asyncio", log_config=None, timeout_graceful_shutdown=self.MCP_SHUTDOWN_TIMEOUT
        )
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
        """Serve until the worker exits, then record how it ended.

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
        """Stop this server once any concurrent start or stop has finished."""
        with self._lifecycle_lock:
            self._mcp_stop()

    def _mcp_stop(self) -> None:
        """Stop serving: undo what the start got done, in whatever state it finds the run.

        Does nothing when there is no run, or when a stop of it has finished already. A stop which Ctrl-C cut short before
        it had finished is finished by the next one, so stopping again is always enough. Otherwise it asks the server to
        stop, and waits a while for the worker. Whether the worker has ended or not, it then closes the socket, and lets go
        of the logging where no worker started; a worker always lets go of it itself, as its last act. Ctrl-C during the
        wait does not prevent that; it is raised once it is done. The run stays, so that mcp_status() can say what became
        of it; the next start replaces it.
        """
        self.active = False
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
        failure; a stop which was asked for; how the worker ended by itself; and, with no run, no configured port or no start.
        """
        run = self._mcp_run
        lines = [f"No MCP server: {'no port was configured' if self.mcp_port is None else 'it has not been started'}"]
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
        failed = [each.path for each in snapshot.descriptions.values() if each.error is not None]
        if failed:
            lines.append(f"{len(failed)} could not be described: {', '.join(failed)}")
        if self.mcp_build_error is not None:
            lines.append(f"The description is out of date: the last rebuild failed: {self.mcp_build_error}")
        records = _shared_logging.records()[-RECORDS_SHOWN:]
        if records:
            lines.append("Recent log records from every MCP server this process has run:")
            lines.extend(f"  {_record_line(record)}" for record in records)
        return lines

    def _mcp_asgi_app(self) -> Any:
        """Return the SDK's application, which serves the one tool. A seam for tests.

        The tool reads the latest snapshot once, into a local, and answers from that alone: the main thread may publish a
        new one at any moment, and a snapshot never changes once it has been published.
        """
        sdk = importlib.import_module("mcp.server")
        exceptions = importlib.import_module("mcp.server.mcpserver.exceptions")
        types = importlib.import_module("mcp.types")

        package = importlib.import_module(".", __package__)  # not by the name cmd2, which a vendored copy does not have
        with _root_logger_left_alone():  # MCPServer() calls logging.basicConfig()
            server = sdk.MCPServer(self.mcp_name, instructions=INSTRUCTIONS, version=getattr(package, "__version__", ""))
        read_only = types.ToolAnnotations(read_only_hint=True, open_world_hint=False)

        def read_help(command: str = "") -> str:
            """Read the application's help, as plain text. Nothing is run.

            With no command, list the application's commands by help category, with a line about each. Also listed:
            the help topics which are not commands, the shortcuts, aliases and macros (other words the person can type,
            which stand for commands), and the rules for typing a command line.

            command is a command's name, or a path with spaces, such as "server add", which names a subcommand. The
            answer is its usage and help, as the application's own help command shows them. After the help comes what it
            leaves out: choices it does not list, each parser default, written as JSON (it is declared by argparse; the
            application can supply a different value when the argument is omitted), options which the command before a
            subcommand requires, and the usage as the parser reads it, where the application wrote the usage in the help.
            """
            snapshot = self.mcp_snapshot
            try:
                return answer_help(snapshot, command)
            except (UnknownCommandError, DescriptionUnavailableError) as error:
                if snapshot.stale_reason is not None:
                    raise exceptions.ToolError(f"{error} {OUT_OF_DATE}{snapshot.stale_reason}") from error
                raise exceptions.ToolError(str(error)) from error

        # Plain text alone: with structured output the SDK would send the same text a second time, wrapped in JSON.
        server.add_tool(read_help, name="help", annotations=read_only, structured_output=False)
        return server.streamable_http_app(host=HOST, json_response=True, stateless_http=True)

    def _mcp_rebuild(self) -> None:
        """Publish a new description, unless a command is in progress or preloop() has not returned. Never raises an Exception.

        Does nothing on any thread but the command thread: parsers may only be read where the application uses them. A
        command on another thread does not hold back the description either.

        A build which fails as a whole keeps the description there is, or, when there is none yet, publishes an empty one
        which carries the error. Each failure is reported once, and again only if it comes back after a success.

        It holds cmd2's sigint_protection while it builds, which holds off Ctrl-C once cmdloop() has installed cmd2's
        handler: before the first line is read, before each prompt, and at the end of each command. A build in an
        mcp_start() which the application calls itself, before cmdloop() or without it, comes before that, so Ctrl-C there
        raises KeyboardInterrupt, which leaves the start before it has taken anything.
        """
        if not self.active or self._in_progress.commands != 0 or self._mcp_starting:
            return
        if threading.get_ident() != self._command_thread:
            return
        with self._app.sigint_protection:
            warnings: list[str] = []
            self._in_progress.commands += 1  # so that a command which a parser factory runs does not build one as well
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
                reported = {(each.path, each.error) for each in self.mcp_snapshot.descriptions.values()}
                self.mcp_snapshot = snapshot
                self.mcp_build_error = None
                warnings.extend(
                    f'MCP: "{each.path}": {each.error}'
                    for each in snapshot.descriptions.values()
                    if each.error is not None and (each.path, each.error) not in reported
                )
            finally:
                self._in_progress.commands -= 1
            for warning in warnings:
                # A warning which cannot be written has nowhere else to go, and a rebuild never raises.
                with contextlib.suppress(Exception):
                    self._app.pwarning(warning)

    def _mcp_build(self) -> Snapshot:
        """Describe the application as the next generation, reusing what has not changed. A seam for tests."""
        last = self.mcp_snapshot
        return build_snapshot(self._app, last.generation + 1, self.mcp_leave_out, last.descriptions)
