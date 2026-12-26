"""Exercise pipeline job control through a real controlling terminal and outer shell."""

import codecs
import contextlib
import functools
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pyte
import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX job control")

# More output than a pipe and the relay's pipe hold, so a producer blocks until the consumer reads. Linux sizes a pipe
# in pages, 16 by default, so follow the page size: 256 KiB with 4 KiB pages, 4 MiB with the 64 KiB pages of ppc64le.
PIPE_FILL = 64 * (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096)


def describe_processes(root: int, master: int) -> str:
    """Report the terminal's foreground group and every descendant of root, for a timeout.

    A silent transcript says only that nothing happened. Process states (T for stopped)
    and wait channels say which process was waiting for whom.
    """
    try:
        foreground: object = os.tcgetpgrp(master)
    except OSError as error:
        foreground = error
    try:
        listing = subprocess.run(
            ["ps", "-e", "-o", "pid,ppid,pgid,stat,wchan,command"], capture_output=True, text=True, check=False
        )
    except OSError as error:
        return f"foreground process group: {foreground}\nno process listing: {error}"
    rows = listing.stdout.splitlines()
    parents = {}
    for row in rows[1:]:
        fields = row.split(maxsplit=2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            parents[int(fields[0])] = int(fields[1])
    family = {root}
    while True:
        grown = family | {pid for pid, parent in parents.items() if parent in family}
        if grown == family:
            break
        family = grown
    described = [row for row in rows[1:] if row.split(maxsplit=1)[0].isdigit() and int(row.split(maxsplit=1)[0]) in family]
    return "\n".join([f"foreground process group: {foreground}", rows[0] if rows else "", *described])


# The programs in these tests' pipelines use the standard library alone, and start in half the time without the site module.
PYTHON = f"{shlex.quote(sys.executable)} -I -S"


def process_states(*pids: int) -> list[str] | None:
    """Each process's state as ps reports it, or None unless every process still exists."""
    found = []
    # One at a time: asked about several, the ps of macOS lists every process there is, which takes 100 times as long.
    for pid in set(pids):
        listing = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
        found += listing.stdout.split()
    return found if len(found) == len(set(pids)) else None


def stopped(*pids: int) -> bool:
    """Whether every process is stopped, not merely deprived of the terminal.

    The shell takes the terminal back as soon as its child stops, but a grandchild still
    blocked in a one-byte terminal read is woken by the stop signal and, if a keystroke
    has arrived by then, consumes it before it stops. Typing has to wait for the whole job.
    """
    found = process_states(*pids)
    return found is not None and all(state.startswith("T") for state in found)


def running(*pids: int) -> bool:
    """Whether no process is stopped, so that Ctrl-Z can stop each one.

    A process that is stopped already, such as a pager that read the terminal from the
    background, discards the SIGTSTP of Ctrl-Z rather than keeping it until it goes on.
    """
    found = process_states(*pids)
    return found is not None and not any(state.startswith("T") for state in found)


class Session:
    """A cmd2 application in the foreground job of an interactive bash, on a terminal of their own.

    The terminal is a pseudo-terminal, and pyte models its screen and answers for it, such as
    with the position of the cursor.
    """

    def __init__(self, server: socket.socket, directory: Path) -> None:
        self._server = server
        self._directory = directory
        self._application_pid = directory / "application.pid"
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.transcript = ""
        self.screen = pyte.Screen(80, 24)
        self.screen.write_process_input = self.send
        self._stream = pyte.Stream(self.screen)
        # The terminal, and the process that leads its session: the shell, or the application if it has none
        self.master = -1
        self._hung_up = False
        # What to do before the session is killed, such as to release a process of a pipeline, which it would not kill
        self.at_close: list[Callable[[], object]] = []
        self.leader = 0
        self.application = 0

    def start(self, source: str, launcher: str = "direct") -> None:
        """Start the application, and wait for its prompt, which has to be ``TEST> ``.

        :param source: the source of the application
        :param launcher: what bash starts it with: "direct" for nothing else, "sh" or "uv" for a wrapper between them,
                         "exec" for an application that has replaced bash, or "fresh" for a Python process of its own
                         that bash starts, with nothing forked from tests/job_control_server.py
        """
        import fcntl
        import pty
        import struct
        import termios

        shell = shutil.which("bash")
        if shell is None:
            pytest.skip("requires an interactive bash shell")
        uv = shutil.which("uv")
        if launcher == "uv" and uv is None:
            pytest.skip("requires uv")
        if launcher == "fresh":
            source = f"import job_control_server\njob_control_server.shorten_start_wait()\n{source}"
        application = self._directory / "application.py"
        application.write_text(source, encoding="utf-8")
        job, ended = self._directory / "job.fifo", self._directory / "ended.fifo"
        os.mkfifo(job)
        os.mkfifo(ended)
        request = {
            "shell": None if launcher == "exec" else shell,
            # Exercise the same pipeline shell on developer machines and in CI. An inherited zsh can exec the pager directly,
            # hiding bash's stop/wait behavior.
            "env": dict(os.environ, TERM="xterm-256color", PS1="OUTER> ", SHELL=shell),
            "application": str(application),
            "application_pid": str(self._application_pid),
            "job": None if launcher == "fresh" else str(job),
            "ended": str(ended),
        }
        request_path = self._directory / "session.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        socket.send_fds(self._server, [os.fsencode(request_path)], [slave])
        os.close(slave)
        self.leader = int(self._server.recv(64))
        if launcher != "exec":
            self.wait_until(lambda: "OUTER> " in self.transcript)
            if launcher == "fresh":
                tests = Path(__file__).resolve().parent
                path = shlex.quote(os.pathsep.join(map(str, (tests.parent, tests))))
                command = (
                    f"COVERAGE_PROCESS_CONFIG= PYTHONPATH={path} {shlex.quote(sys.executable)} {shlex.quote(str(application))}"
                )
            else:
                # Become the job the application joins, and last as long as it does.
                script = self._directory / "job.sh"
                script.write_text(
                    f"echo $$ > {shlex.quote(str(job))}\nread -r _ < {shlex.quote(str(ended))}\n", encoding="utf-8"
                )
                command = f"{shlex.quote(shell)} {shlex.quote(str(script))}"
            if launcher == "sh":
                command = f"{shlex.quote(shell)} -c {shlex.quote(command + '; :')}"
            elif launcher == "uv":
                command = f"{shlex.quote(uv or '')} run --no-project -- {command}"
            self.send(command + "\n")
        self.wait_until(lambda: "TEST>" in self.display)
        # A foreground-group query is an observation, not the child's identity. It can change during startup and handoffs. Only
        # a job bash has just started, which is at its prompt, is sure to be the application.
        self.application = self.foreground if launcher == "fresh" else int(self._application_pid.read_text())
        self.wait_until(lambda: self.foreground == os.getpgid(self.application))

    @property
    def display(self) -> str:
        """The text on the screen."""
        return "\n".join(self.screen.display)

    @property
    def foreground(self) -> int:
        """The process group that owns the terminal."""
        return os.tcgetpgrp(self.master)

    @property
    def shell_owns_terminal(self) -> bool:
        return self.foreground == self.leader

    @property
    def pipeline_owns_terminal(self) -> bool:
        """Whether neither the shell nor the application's job owns the terminal."""
        return self.foreground not in (self.leader, os.getpgid(self.application))

    def send(self, data: str) -> None:
        """Type at the terminal."""
        os.write(self.master, data.encode())

    def command(self, line: str) -> None:
        """Enter a command at the application's prompt.

        It is pasted, which prompt-toolkit reads as one key. A line with the paths of these
        tests' programs takes it longer to read typed than most of them take to run.
        """
        self.send(f"\x1b[200~{line}\x1b[201~\n")

    def wait_until(self, predicate: Callable[[], object], report: Callable[[], str] = str) -> None:
        """Read what the terminal is sent until the predicate holds."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self._read(0.005)
            if predicate():
                return
        pytest.fail(
            f"terminal condition timed out:\n{self.transcript}\n{describe_processes(self.leader, self.master)}\n{report()}"
        )

    def _read(self, timeout: float) -> None:
        """Take in what the terminal is sent within the timeout."""
        if self._hung_up or not select.select([self.master], [], [], timeout)[0]:
            if self._hung_up:
                time.sleep(timeout)
            return
        # Once its last process has closed the terminal, as an application without a shell does by ending, Linux reports an
        # error and macOS the end of the output.
        try:
            data = os.read(self.master, 65536)
        except OSError:
            data = b""
        self._hung_up = not data
        text = self._decoder.decode(data)
        self.transcript += text
        self._stream.feed(text)

    def wait_for(self, text: str, start: int = 0) -> None:
        """Wait for text in the transcript, from start on."""
        self.wait_until(lambda: text in self.transcript[start:])

    def pause(self, seconds: float) -> None:
        """Allow time for something that should not happen."""
        deadline = time.monotonic() + seconds
        self.wait_until(lambda: time.monotonic() >= deadline)

    def suspend(self, *pids: int) -> None:
        """Press Ctrl-Z, and wait for the shell's prompt and for the application and pids to stop.

        The job's other processes can stop first, which is all the shell waits for. Continued
        before it has stopped as well, the application would stay stopped for good.
        """
        start = len(self.transcript)
        self.send("\x1a")
        self.wait_until(lambda: self.shell_owns_terminal and "OUTER> " in self.transcript[start:])
        self.wait_until(lambda: stopped(self.application, *pids))

    def quit(self) -> None:
        """Leave the application, and wait until it has ended."""
        self.send("quit\n")
        self.wait_until(self._application_ended)
        # Its process ID may be given to another process from here on.
        self.application = 0
        self._application_pid.unlink(missing_ok=True)

    def _application_ended(self) -> bool:
        try:
            os.kill(self.application, 0)
        except ProcessLookupError:
            return True
        return False

    def close(self) -> None:
        """Kill what is left of the session, and release the terminal."""
        for release in self.at_close:
            release()
        if not self.application and self._application_pid.exists():
            # It never got as far as its prompt.
            self.application = int(self._application_pid.read_text() or 0)
        if self.application:
            # The application's whole job, with any wrapper around it, stopped or not
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(self.application), signal.SIGKILL)
        if self.leader:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.leader, signal.SIGKILL)
        if self.master >= 0:
            os.close(self.master)


# The values of finish with which the pager counts interrupts rather than ending at the first
INTERRUPTS = ("interrupts", "every_interrupt", "thread_interrupts")


@pytest.fixture
def session(session_server, tmp_path) -> Iterator[Session]:
    session = Session(session_server, tmp_path)
    try:
        yield session
    finally:
        session.close()


@pytest.mark.parametrize(
    ("finish", "stops", "shell_child", "launcher", "producer", "relay"),
    [
        pytest.param("every_interrupt", 0, False, "direct", "command", "main", id="direct-signals"),
        pytest.param("thread_interrupts", 0, False, "direct", "command", "main", id="direct-thread-signals"),
        pytest.param("interrupts", 2, True, "sh", "command", "main", id="wrapper-signals-and-job-control"),
        pytest.param("exit_sigint", 2, False, "fresh", "command", "main", id="fresh-stop-and-interrupt-busy-producer"),
        pytest.param("exit_sigint", 1, True, "uv", "command", "worker", id="uv-stop-and-interrupt-busy-producer"),
        pytest.param("exit_sigint", 0, False, "direct", "shell", "main", id="interrupt-busy-shell-producer"),
        pytest.param("exit_sigint", 2, True, "sh", "shell", "worker", id="wrapper-stop-and-interrupt-busy-shell-producer"),
        pytest.param("read_input", 0, False, "direct", "command", "main", id="nested-prompt"),
        pytest.param("shell_input", 0, True, "direct", "command", "main", id="shell-input"),
        pytest.param("direct_input", 0, False, "sh", "command", "main", id="direct-input-with-toolbar-off"),
        pytest.param("direct_input", 0, False, "exec", "command", "main", id="direct-input-in-orphaned-session"),
        pytest.param("interrupts", 0, False, "exec", "command", "main", id="orphaned-job-control"),
    ],
)
def test_pipeline_stops_with_cmd2_and_returns_terminal(
    tmp_path, session, finish, stops, shell_child, launcher, producer, relay
) -> None:
    import fcntl
    import struct
    import termios

    pager = tmp_path / "pager.py"
    pager_pid = tmp_path / "pager.pid"
    interrupts = tmp_path / "interrupts"
    pager.write_text(
        "import errno, os, pathlib, select, signal, sys, termios, tty\n"
        f"if {launcher == 'exec'!r}: assert signal.getsignal(signal.SIGTSTP) == signal.SIG_IGN\n"
        # Interactive bash leaves TTIN/TTOU ignored when exec replaces it. Give the simulated pager normal terminal-access
        # stops: EOF can arrive before cmd2 lends it the terminal, and an ignored TTIN makes that read fail with EIO instead of
        # waiting for the handoff. Preserve the inherited TSTP policy.
        "signal.signal(signal.SIGTTIN, signal.SIG_DFL)\n"
        "signal.signal(signal.SIGTTOU, signal.SIG_DFL)\n"
        f"pathlib.Path({str(pager_pid)!r}).write_text(str(os.getpid()))\n"
        f"if {finish != 'exit_sigint'!r}: sys.stdin.read()\n"
        # Like less, use an inherited terminal descriptor for keyboard input when stdin is a pipe. This also works in the
        # broken detached-session case.
        "with os.fdopen(os.dup(sys.stderr.fileno()), 'rb', buffering=0) as terminal:\n"
        "    saved = termios.tcgetattr(terminal)\n"
        "    def setcbreak():\n"
        "        while True:\n"
        "            try:\n"
        "                tty.setcbreak(terminal)\n"
        "                return\n"
        "            except termios.error as error:\n"
        "                if error.args[0] != errno.EINTR: raise\n"
        # A signal that lands as the pager goes back to a blocking read, after Python last checked for one, does not interrupt
        # that read: its handler runs only once the next key arrives. So Ctrl-C sent just after the pager reports a key would
        # go unanswered. Wait for keys in select() with a wakeup descriptor instead, which every handled signal makes readable.
        "    wakeup, wakeup_write = os.pipe()\n"
        "    os.set_blocking(wakeup_write, False)\n"
        "    signal.set_wakeup_fd(wakeup_write)\n"
        # os.write rather than print: a signal handler that uses buffered stdout raises "reentrant call inside
        # <_io.BufferedWriter>" when the signal lands mid-write, which happens when the job is stopped while still reporting
        # readiness.
        "    def resume(*args):\n"
        "        setcbreak()\n"
        "        os.write(1, b'PAGER_RESUMED\\n')\n"
        "    signal.signal(signal.SIGCONT, resume)\n"
        "    def interrupt(*args):\n"
        f"        fd = os.open({str(interrupts)!r}, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)\n"
        "        os.write(fd, b'I')\n"
        "        os.close(fd)\n"
        "        os.write(1, b'PAGER_INTERRUPT\\n')\n"
        f"    signal.signal(signal.SIGINT, {'signal.SIG_DFL' if finish == 'exit_sigint' else 'interrupt'})\n"
        "    try:\n"
        "        setcbreak()\n"
        "        os.write(1, b'PAGER_READY\\n')\n"
        "        while True:\n"
        "            ready = select.select([terminal, wakeup], [], [])[0]\n"
        "            if wakeup in ready: os.read(wakeup, 4096)\n"
        "            if terminal not in ready: continue\n"
        "            key = os.read(terminal.fileno(), 1)\n"
        "            if key == b'q': break\n"
        "            if key == b'p': os.write(1, b'PAGER_ALIVE\\n')\n"
        "    finally:\n"
        "        termios.tcsetattr(terminal, termios.TCSANOW, saved)\n",
        encoding="utf-8",
    )
    interrupt_request = tmp_path / "interrupt.request"
    last_result = tmp_path / "last_result"
    application = (
        "from cmd2 import Cmd, ToolbarMode\n"
        "from cmd2.plugin import CommandFinalizationData\n"
        "import getpass, os, pathlib, signal, threading, time\n"
        "signal.signal(signal.SIGTSTP, signal.SIG_DFL)\n"
        f"if {relay == 'worker'!r}:\n"
        # The kernel may hand a signal to a thread other than the one it was aimed at. Deliver the job-control relay to the
        # watcher that sends it, so the main thread, blocked in a pipe write or a wait, only learns of it if it returns on its
        # own.
        "    _pthread_kill = signal.pthread_kill\n"
        "    signal.pthread_kill = lambda thread_id, signum: _pthread_kill(threading.get_ident(), signum)\n"
        "class App(Cmd):\n"
        "    def do_busy(self, statement):\n"
        "        os.write(2, b'BUSY_READY\\n')\n"
        f"        self.stdout.write('x' * {PIPE_FILL})\n"
        "        self.stdout.flush()\n"
        "        time.sleep(30)\n"
        "    def do_ask(self, statement):\n"
        "        self.poutput(self.read_input('INPUT> '))\n"
        "    def do_direct(self, statement):\n"
        f"        self.stdout.buffer.write(b'x' * {PIPE_FILL})\n"
        "        self.stdout.flush()\n"
        "        assert self.select('first second', 'SELECT> ') == 'first'\n"
        "        assert input('PLAIN> ') == 'answer'\n"
        "        assert getpass.getpass('SECRET> ') == 'secret'\n"
        "        os.write(2, b'RAW> ')\n"
        "        assert os.read(0, 7) == b'direct\\n'\n"
        "        self.poutput('INPUT_COMPLETE')\n"
        "    def record_result(self, data: CommandFinalizationData) -> CommandFinalizationData:\n"
        f"        pathlib.Path({str(last_result)!r}).write_text(repr(self.last_result))\n"
        "        return data\n"
        f"app = App(bottom_toolbar_mode=ToolbarMode.{'OFF' if finish == 'direct_input' else 'RESERVED'})\n"
        "app.register_cmdfinalization_hook(app.record_result)\n"
        "app.prompt = 'TEST> '\n"
        "app.debug = True\n"
        "app.main_session.bottom_toolbar = 'STATUS'\n"
        f"if {finish in INTERRUPTS!r}:\n"
        "    def interrupt_from_worker():\n"
        f"        request = pathlib.Path({str(interrupt_request)!r})\n"
        "        for _ in range(2):\n"
        "            while not request.exists():\n"
        "                time.sleep(0.005)\n"
        "            request.unlink()\n"
        # A process-directed signal can be delivered to any unblocked thread. Force that case so an indefinite main-thread wait
        # cannot pass by luck.
        "            signal.pthread_kill(threading.get_ident(), signal.SIGINT)\n"
        "    threading.Thread(target=interrupt_from_worker, daemon=True).start()\n"
        "app.cmdloop()\n"
    )
    # Each resize with the size read back straight after it, to tell a resize that never took effect from one undone later.
    resizes: list[str] = []

    def terminal_size() -> tuple[int, int]:
        rows, columns, _, _ = struct.unpack("HHHH", fcntl.ioctl(session.master, termios.TIOCGWINSZ, b"\0" * 8))
        return rows, columns

    def stop_background_output():
        """Set TOSTOP, so that a write from the background stops the writer.

        Ctrl-C's handler may write while cmd2 has lent the terminal to the pager. Set it only
        while cmd2's command runs: bash intermittently stops a job it has just started on a
        TOSTOP terminal, before the job runs a line of its own. When the job stops, bash
        restores its own terminal modes, so its commands during the stop run without it.
        """
        settings = termios.tcgetattr(session.master)
        settings[3] |= termios.TOSTOP
        termios.tcsetattr(session.master, termios.TCSANOW, settings)

    wait_until = functools.partial(
        session.wait_until, report=lambda: f"resizes: {resizes}\nterminal size at timeout: {terminal_size()}"
    )
    send = session.send
    pipeline_group = None
    try:
        session.start(application, launcher)
        app_pid = session.application
        # Never use an unverified foreground query as a kill()/killpg() destination.
        job_group = os.getpgid(app_pid)
        assert job_group > 1
        command = "busy" if finish == "exit_sigint" else "help -v"
        if producer == "shell":
            # A shell command writes into the pipe itself rather than through cmd2's stdout, so cmd2 cannot lend the terminal
            # write by write. Like seq or git log, this producer dies from SIGINT rather than handling it.
            busy_script = tmp_path / "busy.py"
            busy_script.write_text(
                "import os, signal, sys, time\n"
                "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
                "os.write(2, b'BUSY_READY\\n')\n"
                f"sys.stdout.write('x' * {PIPE_FILL})\n"
                "sys.stdout.flush()\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            command = f"shell {PYTHON} {shlex.quote(str(busy_script))}"
        if finish == "read_input":
            command = "ask"
        elif finish == "direct_input":
            command = "direct"
        elif finish == "shell_input":
            input_script = tmp_path / "input.py"
            input_script.write_text("import os\nos.write(2, b'INPUT> ')\ninput()\n", encoding="utf-8")
            command = f"shell {PYTHON} {shlex.quote(str(input_script))}"
        pipe_command = f"{PYTHON} {shlex.quote(str(pager))}"
        if shell_child:
            # Keep a shell between Popen and the terminal reader, rather than allowing the final command to replace it with
            # exec.
            pipe_command = f"bash -c {shlex.quote(pipe_command + '; :')}"
        session.command(f"{command} | {pipe_command}")
        if finish == "direct_input":
            for prompt, response in (("SELECT>", "\r"), ("PLAIN>", "answer\n"), ("SECRET>", "secret\n"), ("RAW>", "direct\n")):
                wait_until(lambda prompt=prompt: prompt in session.display)
                assert session.foreground == job_group
                send(response)
        if finish in ("read_input", "shell_input"):
            wait_until(lambda: any(line.startswith("INPUT>") for line in session.screen.display))
            send("answer\n")
        # Whole lines only: a traceback naming the marker must not satisfy the wait.
        wait_until(lambda: "PAGER_READY\r\n" in session.transcript)
        if finish == "exit_sigint":
            wait_until(lambda: "BUSY_READY\r\n" in session.transcript)
        pager_process = int(pager_pid.read_text())
        pipeline_group = os.getpgid(pager_process)
        assert pipeline_group > 1
        assert pipeline_group != job_group
        # Readiness output can precede the foreground handoff. Send terminal signals and keystrokes only once the pipeline can
        # receive them.
        wait_until(lambda: session.foreground == pipeline_group)
        if finish == "exit_sigint":
            stop_background_output()
        if launcher == "exec":
            # There is no outer shell to run fg: Ctrl-Z must leave the pager usable. Require a fresh read acknowledgement, not
            # a SIGCONT.
            start = len(session.transcript)
            send("\x1ap")
            wait_until(lambda: "PAGER_ALIVE\r\n" in session.transcript[start:])
            assert session.foreground == pipeline_group
        for rows in (12, 24)[:stops]:
            # Owning the terminal is not enough. When cmd2 takes it back between lends, a pager blocked reading it is stopped,
            # with the rest of its group, and the pipeline's watcher continues them only some time after the next lend. A
            # Ctrl-Z meanwhile is discarded by the processes stopped already, and that continue undoes it for the rest.
            wait_until(lambda: running(pipeline_group, pager_process))
            send("\x1a")
            wait_until(lambda: session.shell_owns_terminal)
            wait_until(lambda: stopped(job_group, app_pid, pager_process))
            start = len(session.transcript)
            # A child left running can steal these keystrokes from the shell.
            send("printf 'SHELL_%s\\n' OWNS_INPUT\n")
            wait_until(lambda start=start: "SHELL_OWNS_INPUT" in session.transcript[start:])
            session.screen.resize(lines=rows, columns=80)
            # The shell sees the resize while the job is stopped. Under a loaded parallel run the pseudo-terminal occasionally
            # reports its old size again, though every process of the job is stopped and nothing here sets a size. So confirm
            # the size through the shell, and resize again if it saw the old one. Every attempt is reported on failure.
            for _ in range(5):
                fcntl.ioctl(session.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, 80, 0, 0))
                resizes.append(f"requested {rows}x80, read back {terminal_size()}")
                start = len(session.transcript)
                send("stty size\n")
                # Bash 5.1+ turns bracketed paste off with "\x1b[?2004l\r" before running the command, so the reply may follow
                # a bare "\r" rather than "\r\n".
                wait_until(lambda start=start: re.search(r"[\r\n]\d+ \d+\r\n", session.transcript[start:]) is not None)
                reply = re.search(r"[\r\n](\d+) (\d+)\r\n", session.transcript[start:])
                assert reply is not None
                resizes.append(f"the shell saw {reply.group(1)}x{reply.group(2)}")
                if reply.groups() == (str(rows), "80"):
                    break
            else:
                pytest.fail(f"the shell never saw a {rows}x80 terminal: {resizes}")
            start = len(session.transcript)
            send("fg\n")
            wait_until(lambda start=start: "PAGER_RESUMED\r\n" in session.transcript[start:])
            assert session.foreground == pipeline_group
            if finish == "exit_sigint":
                stop_background_output()
        if finish == "exit_sigint":
            send("\x03")
        elif finish in INTERRUPTS:
            # Exercise every signal route on this live pipeline, avoiding a fresh interpreter and terminal setup for each
            # overlapping matrix combination.
            sources = ["terminal", "process", "thread", "group"]
            # A second real interrupt must not be suppressed. Those sent to a worker thread have a combination of their own:
            # cmd2 takes 0.1 seconds to notice each.
            if finish == "every_interrupt":
                sources = ["terminal", "terminal", "process", "process", "group", "group"]
            elif finish == "thread_interrupts":
                sources = ["thread", "thread"]
            for expected_count, source in enumerate(sources, start=1):
                if source == "process":
                    # Signal cmd2 alone, as with `kill -INT <cmd2-pid>`.
                    os.kill(app_pid, signal.SIGINT)
                elif source == "thread":
                    interrupt_request.touch()
                elif source == "group":
                    os.killpg(pipeline_group, signal.SIGINT)
                else:
                    send("\x03")
                wait_until(lambda count=expected_count: session.transcript.count("PAGER_INTERRUPT\r\n") >= count)
                # Once the pager reads a key, its handler is done with this interrupt, so it counts a duplicate on its own
                # rather than merging it with the next.
                start = len(session.transcript)
                send("p")
                wait_until(lambda start=start: "PAGER_ALIVE\r\n" in session.transcript[start:])
                assert interrupts.read_text() == "I" * expected_count
            if finish == "every_interrupt":
                # cmd2 can take as long as this to pass an interrupt on.
                session.pause(0.1)
                assert interrupts.read_text() == "I" * len(sources)
        if finish != "exit_sigint":
            send("q")
        wait_until(lambda: session.foreground == job_group and "TEST>" in session.display)
        if producer == "shell":
            # Ctrl-C reached the producer directly, as in a shell pipeline. It did not merely die of a broken pipe once the
            # pager was gone.
            # The file exists before cmd2 has written to it.
            wait_until(lambda: last_result.exists() and last_result.read_text() != "")
            assert last_result.read_text() == repr(-signal.SIGINT)
        start = len(session.transcript)
        send("help quit\n")
        wait_until(lambda: "Exit this application" in session.transcript[start:])
        session.quit()
        if launcher != "exec":
            wait_until(lambda: session.shell_owns_terminal)
    finally:
        # Kill only this test's job, including stopped descendants, on assertion failure.
        if pager_pid.exists():
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(pager_pid.read_text()), signal.SIGKILL)
        if pipeline_group is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pipeline_group, signal.SIGKILL)


def test_pipeline_from_worker_thread_stays_isolated(session) -> None:
    """A pipe started off the main thread cannot install job-control handlers.

    It must fall back to running the pipeline in its own session, as before, rather
    than failing after Popen and leaving the child unreaped.
    """
    session.start(
        "from cmd2 import Cmd\n"
        "import os, threading\n"
        "class App(Cmd):\n"
        "    def do_thread(self, _):\n"
        "        outcome = []\n"
        "        worker = threading.Thread(target=lambda: outcome.append(self.onecmd_plus_hooks('help quit | cat')))\n"
        "        worker.start()\n"
        "        worker.join()\n"
        "        try:\n"
        "            reaped = os.waitpid(-1, os.WNOHANG)\n"
        "        except ChildProcessError:\n"
        "            reaped = None\n"
        "        os.write(1, f'WORKER_DONE {outcome} {reaped}\\n'.encode())\n"
        "app = App()\n"
        "app.prompt = 'TEST> '\n"
        "app.cmdloop()\n"
    )
    session.send("thread\n")
    # The whole line: a partial read must not satisfy the wait before the reap result arrives.
    session.wait_until(lambda: re.search(r"WORKER_DONE .*\r\n", session.transcript) is not None)
    assert "Exit this application" in session.transcript
    assert "WORKER_DONE [False] None" in session.transcript
    session.quit()


def suspend_and_resume(session, mode, command_source, command, waiting, finish) -> None:
    """Start a command under an interactive bash, stop it with Ctrl-Z, resume it with fg, and let it finish.

    The display thread sends the stop signal, which the kernel may hand to the main
    thread. Unless the sending thread stops synchronously too, it restores raw mode
    before the job has stopped, the shell puts its own modes back on fg, and every
    cursor-position query afterwards is echoed as ^[[row;colR.

    :param mode: the bottom toolbar mode to run the application with
    :param command_source: source of the application's ``do_`` method for the command
    :param command: the command to type
    :param waiting: returns whether the screen it is given shows the command waiting
    :param finish: given ``send``, makes the waiting command finish
    """
    session.start(
        "from cmd2 import Cmd, ToolbarMode\n"
        "class App(Cmd):\n"
        f"{command_source}"
        # A refreshing toolbar, as in the examples: its periodic redraws are what turn a cooked terminal into a stream of
        # echoed cursor reports.
        f"app = App(bottom_toolbar_mode=ToolbarMode.{mode.upper()}, refresh_interval=0.02)\n"
        "app.prompt = 'TEST> '\n"
        "app.main_session.bottom_toolbar = 'STATUS'\n"
        "app.cmdloop()\n"
    )

    def command_waiting():
        return waiting(session.screen)

    session.send(f"{command}\n")
    session.wait_until(command_waiting)
    session.suspend()
    start = len(session.transcript)
    session.send("fg\n")
    session.wait_until(lambda: not session.shell_owns_terminal)
    # Give a broken resume time to start looping before judging the transcript.
    session.pause(0.1)
    resumed = session.transcript[start:]
    echoed = re.findall(r"\^\[\[\d+;\d+R", resumed)
    assert not echoed, f"cursor position reports were echoed after fg: {echoed[:5]}\n{resumed}"
    session.wait_until(command_waiting)
    start = len(session.transcript)
    finish(session.send)
    session.wait_for("TEST>", start)
    session.quit()


@pytest.mark.parametrize("mode", ["reserved", "legacy"])
def test_command_resumes_with_raw_terminal_after_suspend(tmp_path, session, mode) -> None:
    """Ctrl-Z while a command runs under the toolbar, then fg, must leave the terminal raw.

    The command keeps printing, and the display asks the terminal where its cursor is as it
    puts each line above the toolbar. A terminal left cooked would echo every answer.
    """
    release = tmp_path / "release"

    def printing(screen):
        return any(line.startswith("waiting") for line in screen.display)

    suspend_and_resume(
        session,
        mode,
        "    def do_wait(self, statement):\n"
        "        import os, time\n"
        f"        while not os.path.exists({str(release)!r}):\n"
        "            self.poutput('waiting')\n"
        "            time.sleep(0.02)\n",
        "wait",
        printing,
        lambda send: release.touch(),
    )


@pytest.mark.parametrize("mode", ["reserved", "legacy"])
def test_pager_resumes_with_raw_terminal_after_suspend(session, mode) -> None:
    """Ctrl-Z in the built-in pager, then fg, must bring the pager back, not echoed cursor reports."""
    suspend_and_resume(
        session,
        mode,
        "    def do_page(self, statement):\n        self.ppaged('\\n'.join(f'line {n:04d}' for n in range(400)))\n",
        "page",
        lambda screen: any("q: quit" in line for line in screen.display),
        # A cooked terminal would hold the key back until Enter: the pager must quit on q alone.
        lambda send: send("q"),
    )


@pytest.mark.parametrize("mode", ["off", "reserved"])
@pytest.mark.parametrize("parent_delay", [False, True])
def test_pipeline_pager_can_set_terminal_modes_at_startup(tmp_path, session, mode, parent_delay) -> None:
    """A pager such as less puts the terminal in raw mode as it starts, before reading its pipe.

    It has to own the terminal by then. A background tcsetattr() stops it with SIGTTOU, and
    on macOS the call then fails with EINTR once it is continued rather than being restarted.
    less ignores that failure, leaving a cooked terminal: q needs Enter and keys are echoed.

    However late cmd2 gets to hand the terminal over after starting the pipeline, the pager
    must not start before it has.
    """
    import termios

    pager = tmp_path / "pager.py"
    outcome = tmp_path / "outcome"
    pager.write_text(
        "import os, pathlib, sys, termios, tty\n"
        "with os.fdopen(os.dup(sys.stderr.fileno()), 'rb', buffering=0) as terminal:\n"
        "    saved = termios.tcgetattr(terminal)\n"
        "    try:\n"
        # Whether cmd2 had lent the terminal yet, should the attempt fail.
        "        foreground = os.tcgetpgrp(terminal.fileno()) == os.getpgrp()\n"
        # Like less, make a single attempt and carry on whatever comes of it.
        "        try:\n"
        "            tty.setcbreak(terminal)\n"
        "            result = 'ok'\n"
        "        except termios.error as error:\n"
        "            result = f'{error!r}, foreground before the attempt: {foreground}'\n"
        f"        pathlib.Path({str(outcome)!r}).write_text(result)\n"
        "        while os.read(terminal.fileno(), 1) != b'q': pass\n"
        "    finally:\n"
        "        termios.tcsetattr(terminal, termios.TCSANOW, saved)\n",
        encoding="utf-8",
    )
    session.start(
        "import pathlib, time\n"
        "from cmd2 import Cmd, ToolbarMode, utils\n"
        # The pipeline's first wait is cmd2's 0.2s startup check. Hold it open until the pager has reported, so the test does
        # not race that timer on a busy CI runner: what it checks is that the pager owns the terminal throughout the check,
        # however slowly it starts.
        "startup_wait = utils.ProcReader._wait_for_exit\n"
        "def held_startup_wait(reader, timeout=None):\n"
        "    utils.ProcReader._wait_for_exit = startup_wait\n"
        f"    outcome = pathlib.Path({str(outcome)!r})\n"
        "    deadline = time.monotonic() + 5\n"
        "    while time.monotonic() < deadline and not (outcome.exists() and outcome.read_text()):\n"
        "        time.sleep(0.005)\n"
        "    return startup_wait(reader, timeout)\n"
        "utils.ProcReader._wait_for_exit = held_startup_wait\n"
        f"if {parent_delay!r}:\n"
        # Stall between starting the pipeline and handing it the terminal.
        "    start_job_control = utils.ProcReader._manage_terminal\n"
        "    def late_job_control(reader):\n"
        "        time.sleep(0.1)\n"
        "        return start_job_control(reader)\n"
        "    utils.ProcReader._manage_terminal = late_job_control\n"
        f"app = Cmd(bottom_toolbar_mode=ToolbarMode.{mode.upper()})\n"
        "app.prompt = 'TEST> '\n"
        "app.main_session.bottom_toolbar = 'STATUS'\n"
        "app.cmdloop()\n",
    )
    session.command(f"help -v | {PYTHON} {shlex.quote(str(pager))}")
    session.wait_until(outcome.exists)
    session.wait_until(lambda: outcome.read_text() != "")
    assert outcome.read_text() == "ok"
    assert not termios.tcgetattr(session.master)[3] & termios.ICANON
    # A cooked terminal would hold the key back until Enter.
    start = len(session.transcript)
    session.send("q")
    session.wait_for("TEST>", start)
    session.quit()


@pytest.mark.parametrize("producer", ["command", "shell"])
def test_pipeline_children_inherit_an_ordinary_signal_mask(tmp_path, session, producer) -> None:
    """Processes started during a terminal pipeline must not inherit a blocked SIGTTOU.

    cmd2 blocks SIGTTOU for itself while it lends the terminal. A signal mask survives fork
    and exec, so a child spawned with it blocked -- a shell producer, or a subprocess run by
    command code -- would keep it for life, and change terminal modes from the background
    where it should be stopped.
    """
    probe = tmp_path / "probe.py"
    outcome = tmp_path / "outcome"
    probe.write_text(
        "import pathlib, signal\n"
        "blocked = signal.SIGTTOU in signal.pthread_sigmask(signal.SIG_BLOCK, [])\n"
        f"pathlib.Path({str(outcome)!r}).write_text(repr(blocked))\n",
        encoding="utf-8",
    )
    session.start(
        "import subprocess, sys\n"
        "from cmd2 import Cmd\n"
        "class App(Cmd):\n"
        "    def do_probe(self, _):\n"
        "        self.poutput('probing')\n"
        f"        subprocess.run([sys.executable, '-I', '-S', {str(probe)!r}], check=True)\n"
        "app = App()\n"
        "app.prompt = 'TEST> '\n"
        "app.cmdloop()\n"
    )
    command = "probe" if producer == "command" else f"shell {PYTHON} {shlex.quote(str(probe))}"
    start = len(session.transcript)
    session.command(f"{command} | cat")
    session.wait_until(lambda: outcome.exists() and outcome.read_text() != "" and "TEST>" in session.transcript[start:])
    assert outcome.read_text() == "False"
    session.quit()


@pytest.mark.parametrize("suspend", [False, True])
def test_shell_producer_keeps_the_terminal_after_its_consumer_exits(tmp_path, session, suspend) -> None:
    """A shell producer that outlives its consumer still reads the terminal.

    do_shell() lends the terminal to the pipeline's group for as long as the producer runs.
    The consumer's exit must not take it back early: the producer would stop with SIGTTIN on
    its next terminal read, and nothing watches an ordinary shell command for stops.

    Ctrl-Z then reaches the producer alone, since it is all that is left of the foreground
    group. With the consumer's watcher gone, do_shell() has to relay that stop to the
    whole job itself, or it waits forever on a stopped child.
    """
    consumer = tmp_path / "consumer.py"
    consumer.write_text("import os\nos.read(0, 1)\nos.write(2, b'CONSUMER_DONE\\n')\n", encoding="utf-8")
    producer = tmp_path / "producer.py"
    producer.write_text(
        "import contextlib, os, signal, time\n"
        # Interactive bash leaves TTIN ignored in what it execs, which turns a background read into EIO.
        "signal.signal(signal.SIGTTIN, signal.SIG_DFL)\n"
        # Python ignores SIGPIPE, so a write fails once the consumer is gone.
        "with contextlib.suppress(BrokenPipeError):\n"
        "    while True:\n"
        "        os.write(1, b'x')\n"
        "        time.sleep(0.005)\n"
        # Time for cmd2 to learn of the consumer's exit, and to take the terminal back if it is going to
        "time.sleep(0.05)\n"
        "os.write(2, b'PRODUCER> ')\n"
        "os.write(2, b'GOT ' + os.read(0, 7))\n",
        encoding="utf-8",
    )
    session.start("from cmd2 import Cmd\napp = Cmd()\napp.prompt = 'TEST> '\napp.cmdloop()\n")
    session.command(f"shell {PYTHON} {shlex.quote(str(producer))} | {PYTHON} {shlex.quote(str(consumer))}")
    session.wait_for("CONSUMER_DONE\r\n")
    session.wait_for("PRODUCER> ")
    if suspend:
        session.suspend()
        session.send("fg\n")
        session.wait_until(lambda: session.pipeline_owns_terminal)
    session.send("answer\n")
    session.wait_for("GOT answer")
    # cmd2 owns the terminal again once the producer is done.
    start = len(session.transcript)
    session.wait_for("TEST>", start)
    session.send("help quit\n")
    session.wait_for("Exit this application", start)
    session.quit()


@pytest.mark.parametrize("producer", ["subprocess", "script_shell", "nested_pipe"])
def test_pager_gets_the_terminal_for_output_written_to_the_descriptor(tmp_path, session, producer) -> None:
    """A producer that writes to the pipe's descriptor itself, bypassing cmd2's writes, cannot trigger a lend per write.

    Such as a subprocess given self.stdout, a shell command run by a script, or a pipeline nested
    in a piped command. Once the pipe is full, the pager has to be lent the terminal to read the
    keys that let it go on. Otherwise it stops with SIGTTIN while the producer waits on it forever.
    """
    big = tmp_path / "big.py"
    big.write_text("import sys\nsys.stdout.write('x' * 1048576)\n", encoding="utf-8")
    pager = tmp_path / "pager.py"
    pager.write_text(
        "import os, signal, sys\n"
        # Interactive bash leaves TTIN ignored in what it execs, which turns a background read into EIO.
        "signal.signal(signal.SIGTTIN, signal.SIG_DFL)\n"
        "sys.stdin.buffer.read(4096)\n"
        "os.write(2, b'PAGER_READY\\n')\n"
        # Like less, read the keyboard from an inherited terminal descriptor. Quit without draining the pipe, which the
        # producer must then learn of.
        "os.write(2, b'PAGER_GOT ' + os.read(2, 1) + b'\\n')\n",
        encoding="utf-8",
    )
    script = tmp_path / "script.txt"
    script.write_text(
        f"!{PYTHON} {shlex.quote(str(big))}\n" if producer == "script_shell" else "big | cat\n", encoding="utf-8"
    )
    session.start(
        "import subprocess, sys\n"
        "from cmd2 import Cmd\n"
        "class App(Cmd):\n"
        "    def do_sub(self, _):\n"
        f"        subprocess.run([sys.executable, '-I', '-S', {str(big)!r}], stdout=self.stdout, check=False)\n"
        "    def do_big(self, _):\n"
        "        self.poutput('y' * 1048576)\n"
        "app = App()\n"
        "app.prompt = 'TEST> '\n"
        "app.cmdloop()\n"
    )
    command = "sub" if producer == "subprocess" else f"run_script {shlex.quote(str(script))}"
    session.command(f"{command} | {PYTHON} {shlex.quote(str(pager))}")
    session.wait_for("PAGER_READY\r\n")
    # The pipe fills once the pager has read its first chunk.
    session.wait_until(lambda: session.pipeline_owns_terminal)
    start = len(session.transcript)
    # The terminal is still canonical: this pager, unlike less, sets no modes.
    session.send("q\n")
    session.wait_for("PAGER_GOT q", start)
    session.wait_for("TEST>", start)
    session.quit()


def test_ctrl_z_between_pipe_writes_stops_the_whole_pipeline(tmp_path, session) -> None:
    """Ctrl-Z while cmd2 owns the terminal, between writes to its pipe, reaches only cmd2's group.

    A shell would stop the whole job. cmd2 must stop the pipeline along with itself, or a
    consumer that keeps working goes on writing into the shell session, and continue it on fg.
    """
    release = tmp_path / "release"
    ticks = tmp_path / "ticks"
    ticker = tmp_path / "ticker.py"
    ticker.write_text(
        "import os, select, sys\n"
        # Tick until cmd2 closes the pipe.
        "while not select.select([sys.stdin], [], [], 0.005)[0] or sys.stdin.read(1):\n"
        f"    with open({str(ticks)!r}, 'a') as out: out.write('t')\n",
        encoding="utf-8",
    )
    session.start(
        "import os, time\n"
        "from cmd2 import Cmd\n"
        "class App(Cmd):\n"
        "    def do_slow(self, _):\n"
        "        os.write(2, b'SLOW_READY\\n')\n"
        f"        while not os.path.exists({str(release)!r}): time.sleep(0.005)\n"
        "app = App()\n"
        "app.prompt = 'TEST> '\n"
        "app.cmdloop()\n"
    )

    def tick_count() -> int:
        return len(ticks.read_text()) if ticks.exists() else 0

    session.command(f"slow | {PYTHON} {shlex.quote(str(ticker))}")
    session.wait_for("SLOW_READY\r\n")
    session.wait_until(lambda: tick_count() >= 3)
    assert session.foreground == os.getpgid(session.application)
    session.suspend()
    # A tick in flight as the job stops may still land.
    session.pause(0.02)
    stopped_at = tick_count()
    session.pause(0.05)
    assert tick_count() == stopped_at
    start = len(session.transcript)
    session.send("fg\n")
    # Long enough for a second stop. cmd2 must not relay the stop it sent the pipeline as another suspension.
    session.wait_until(lambda: tick_count() > stopped_at + 5)
    release.touch()
    session.wait_for("TEST>", start)
    assert "Stopped" not in session.transcript[start:]
    session.quit()


def test_pipeline_continued_in_the_background_leaves_the_terminal_to_the_shell(tmp_path, session) -> None:
    """After Ctrl-Z, bg continues cmd2 in the background, and the shell keeps the terminal.

    A write that fills the pipe must not lend it to the consumer, nor take it for cmd2 as the
    lend ends: either would leave the shell unable to read its own terminal.
    """
    flood = tmp_path / "flood"
    drain = tmp_path / "drain"
    received = tmp_path / "received"
    consumer = tmp_path / "consumer.py"
    consumer.write_text(
        "import os, sys, time\n"
        # Like a pager waiting for a key, read nothing until told to.
        f"while not os.path.exists({str(drain)!r}): time.sleep(0.005)\n"
        f"open({str(received)!r}, 'w').write(str(len(sys.stdin.buffer.read())))\n",
        encoding="utf-8",
    )
    # However the test ends, the consumer must not wait for good.
    session.at_close.append(drain.touch)
    session.start(
        "import os, sys, time\n"
        "from cmd2 import Cmd\n"
        "class App(Cmd):\n"
        "    def do_flood(self, _):\n"
        "        os.write(2, b'FLOOD_READY\\n')\n"
        f"        while not os.path.exists({str(flood)!r}): time.sleep(0.005)\n"
        "        sys.stderr.write('FLOOD_START\\n')\n"
        "        sys.stderr.flush()\n"
        "        self.stdout.write('x' * 1000000)\n"
        "        self.stdout.flush()\n"
        "app = App()\n"
        "app.prompt = 'TEST> '\n"
        "app.cmdloop()\n"
    )
    session.command(f"flood | {PYTHON} {shlex.quote(str(consumer))}")
    session.wait_for("FLOOD_READY\r\n")
    session.suspend()
    start = len(session.transcript)
    session.send("bg\n")
    session.wait_for("OUTER> ", start)
    # The command fills the pipe from the background, and waits for the consumer.
    flood.touch()
    session.wait_for("FLOOD_START", start)
    session.pause(0.05)
    assert session.shell_owns_terminal, describe_processes(session.leader, session.master)
    start = len(session.transcript)
    session.send("echo AL''IVE\n")
    session.wait_for("ALIVE", start)
    drain.touch()
    session.wait_until(received.exists)
    session.wait_until(lambda: received.read_text() == "1000000")
    # Done with the command, cmd2 stops as it sets the terminal's modes from the background, until fg. Wait for the shell to
    # know. Its fg continues only a job it finds stopped, so one that stops while fg gives it the terminal stays so.
    start = len(session.transcript)
    deadline = time.monotonic() + 10
    while "Stopped" not in session.transcript[start:] and time.monotonic() < deadline:
        session.send("jobs\n")
        session.pause(0.02)
    assert "Stopped" in session.transcript[start:], describe_processes(session.leader, session.master)
    session.wait_until(lambda: stopped(session.application))
    start = len(session.transcript)
    session.send("fg\n")
    session.wait_for("TEST>", start)
    session.quit()
    session.wait_until(lambda: session.shell_owns_terminal and "OUTER> " in session.transcript[start:])


def test_pipeline_when_the_application_ignores_sigchld(session) -> None:
    """With SIGCHLD ignored, the system reaps the pipeline and waitpid() fails with ECHILD.

    The pipeline's watcher must record an exit rather than die with a traceback.
    """
    session.start(
        "import signal\n"
        "from cmd2 import Cmd\n"
        "class App(Cmd):\n"
        "    def do_ignoring(self, statement):\n"
        "        signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
        "        self.onecmd_plus_hooks(statement.args)\n"
        "        self.poutput('IGNORING_DONE')\n"
        "app = App()\n"
        "app.prompt = 'TEST> '\n"
        "app.cmdloop()\n"
    )
    start = len(session.transcript)
    session.command("ignoring help quit | cat")
    session.wait_until(lambda: "IGNORING_DONE" in session.transcript[start:] and "TEST>" in session.transcript[start:])
    assert "Exit this application" in session.transcript[start:]
    # A dying watcher thread reports its traceback on its own time, which nothing here can wait for. Allow another command and
    # a moment more.
    session.send("help quit\n")
    session.wait_until(lambda: session.transcript[start:].count("Exit this application") == 2)
    session.pause(0.05)
    assert "Exception in thread" not in session.transcript[start:]
    assert "Traceback" not in session.transcript[start:]
    session.quit()


def test_ctrl_c_ending_the_pager_does_not_interrupt_protected_code(session) -> None:
    """Code under sigint_protection must not get a KeyboardInterrupt, even from a pipe write.

    A pipe write that finds the consumer ended by Ctrl-C raises KeyboardInterrupt, so a command
    that catches BrokenPipeError is still cancelled. Protected code gets the BrokenPipeError.
    """
    session.start(
        "import os\n"
        "from cmd2 import Cmd\n"
        "class App(Cmd):\n"
        "    def do_protected(self, _):\n"
        "        try:\n"
        "            with self.sigint_protection:\n"
        "                os.write(2, b'WRITING\\n')\n"
        "                self.stdout.write('x' * 1048576)\n"
        "                self.stdout.flush()\n"
        "        except BrokenPipeError:\n"
        "            os.write(2, b'GOT_BROKEN_PIPE\\n')\n"
        "        except KeyboardInterrupt:\n"
        "            os.write(2, b'GOT_KEYBOARD_INTERRUPT\\n')\n"
        "app = App()\n"
        "app.prompt = 'TEST> '\n"
        "app.cmdloop()\n"
    )
    # sleep reads nothing, so the write blocks with the terminal lent to it.
    session.command("protected | sleep 30")
    session.wait_for("WRITING\r\n")
    session.wait_until(lambda: session.pipeline_owns_terminal)
    start = len(session.transcript)
    session.send("\x03")
    session.wait_for("GOT_", start)
    assert "GOT_BROKEN_PIPE" in session.transcript[start:]
    session.wait_for("TEST>", start)
    session.quit()


@pytest.mark.parametrize("launcher", ["plain", "exec"])
@pytest.mark.parametrize("consumer", ["stops", "ignores_ctrl_z"])
def test_ctrl_z_with_a_shell_producer_in_the_pipeline(tmp_path, session, launcher, consumer) -> None:
    """Ctrl-Z in `shell <producer> | <consumer>` suspends the whole job, or none of it.

    The producer joins the pipeline's job. Run from a shell, whichever process stops first
    suspends the job, including when the consumer ignores Ctrl-Z and never stops itself. As a
    session leader, cmd2's job has no shell to resume it, so Ctrl-Z must stop none of it: the
    producer ignores SIGTSTP just as the consumer does. Otherwise the producer stops for good
    while cmd2 waits for it.
    """
    release = tmp_path / "release"
    producer = tmp_path / "producer.py"
    producer.write_text(
        "import os, time\n"
        "os.write(2, b'PRODUCER_READY\\n')\n"
        f"while not os.path.exists({str(release)!r}): time.sleep(0.005)\n"
        "print('PRODUCED')\n",
        encoding="utf-8",
    )
    ignoring = tmp_path / "ignoring.py"
    ignoring.write_text(
        "import os, signal, sys\n"
        "signal.signal(signal.SIGTSTP, signal.SIG_IGN)\n"
        "os.write(2, b'CONSUMER_READY\\n')\n"
        "sys.stdout.write(sys.stdin.read())\n",
        encoding="utf-8",
    )
    session.start(
        "from cmd2 import Cmd\napp = Cmd()\napp.prompt = 'TEST> '\napp.cmdloop()\n",
        "exec" if launcher == "exec" else "direct",
    )
    start = len(session.transcript)
    consumer_command = "cat" if consumer == "stops" else f"{PYTHON} {shlex.quote(str(ignoring))}"
    session.command(f"shell {PYTHON} {shlex.quote(str(producer))} | {consumer_command}")
    session.wait_for("PRODUCER_READY\r\n", start)
    if consumer == "ignores_ctrl_z":
        session.wait_for("CONSUMER_READY\r\n", start)
    # The producer and consumer own the terminal, so Ctrl-Z reaches both.
    session.wait_until(lambda: session.pipeline_owns_terminal)
    if launcher == "plain":
        session.suspend()
        session.send("fg\n")
    else:
        session.send("\x1a")
        session.pause(0.05)
    release.touch()
    session.wait_for("PRODUCED\r\n", start)
    # cmd2 gets its prompt back. The command, sent early, runs once it has.
    session.send("help quit\n")
    session.wait_for("Exit this application", start)
    if launcher == "exec":
        assert "Stopped" not in session.transcript[start:]
    session.quit()


@pytest.mark.parametrize("launcher", ["plain", "exec"])
def test_command_reads_the_terminal_after_a_subprocess_wrote_to_a_slow_pipe(tmp_path, session, launcher) -> None:
    """Command code resumes in the foreground once a subprocess writing to the pipe has finished.

    Its output can still be on its way to a slow consumer. The consumer never reads the keyboard,
    so it is never lent the terminal: were it lent, the command's next terminal read would stop
    cmd2 with SIGTTIN, or fail with EIO in an orphaned session.
    """
    producer = tmp_path / "producer.py"
    producer.write_text(
        "import os, select\n"
        "poller = select.poll()\n"
        "poller.register(1, select.POLLOUT)\n"
        # Fill the pipes, however much they hold, and wait for the consumer for longer than the 0.1 seconds after which cmd2
        # considers lending it the terminal. Then finish, and leave them full.
        "while poller.poll(150):\n"
        "    os.write(1, b'x' * select.PIPE_BUF)\n",
        encoding="utf-8",
    )
    slow = tmp_path / "slow.py"
    slow_pid = tmp_path / "slow.pid"
    slow.write_text(
        f"import os, pathlib, time\npathlib.Path({str(slow_pid)!r}).write_text(str(os.getpid()))\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    try:
        session.start(
            "import os, subprocess, sys\n"
            "from cmd2 import Cmd\n"
            "class App(Cmd):\n"
            "    def do_produce(self, _):\n"
            f"        subprocess.run([sys.executable, '-I', '-S', {str(producer)!r}], stdout=self.stdout, check=True)\n"
            "        os.write(2, b'ASKING\\n')\n"
            "        try:\n"
            "            os.write(2, f'ANSWER={input()}\\n'.encode())\n"
            "        except (OSError, EOFError) as error:\n"
            "            os.write(2, f'READ_FAILED {error!r}\\n'.encode())\n"
            "app = App()\n"
            "app.prompt = 'TEST> '\n"
            "app.cmdloop()\n",
            "exec" if launcher == "exec" else "direct",
        )
        start = len(session.transcript)
        session.command(f"produce | {PYTHON} {shlex.quote(str(slow))}")
        # The subprocess finishes long before the consumer reads its output.
        session.wait_for("ASKING\r\n", start)
        session.send("answer\n")
        session.wait_until(
            lambda: any(text in session.transcript[start:] for text in ("ANSWER=answer", "READ_FAILED", "Stopped"))
        )
        assert "ANSWER=answer" in session.transcript[start:]
    finally:
        # The consumer would run on past the end of the test.
        if slow_pid.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(slow_pid.read_text()), signal.SIGKILL)
