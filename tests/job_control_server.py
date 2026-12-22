"""Start cmd2 applications on terminals of their own, without importing cmd2 again for each one.

The tests of job control need a real cmd2 under a real interactive shell. Starting Python and
importing cmd2 takes most of the time such a test needs, so this process imports it once and forks
for each session. The fork becomes a session leader with the terminal it was given, and then bash.
A child it forked first becomes the application: it joins the job bash starts for it, and so is
stopped, continued and interrupted just as a program bash had started itself.

tests/test_pipeline_job_control.py runs this file as a script, and talks to it over a socket.
"""

import contextlib
import fcntl
import functools
import gc
import json
import os
import runpy
import signal
import socket
import subprocess
import sys
import termios
from collections.abc import Callable

from cmd2 import Cmd, utils


def shorten_start_wait() -> None:
    """Wait less than the 0.2 seconds cmd2 does to see whether a pipeline ends as it starts. None in these tests does."""
    for waiter, name in ((utils.ProcReader, "_wait_for_exit"), (subprocess.Popen, "wait")):
        setattr(waiter, name, functools.partialmethod(_wait_less, getattr(waiter, name)))


def _wait_less(waiter: object, wait: Callable, timeout: float | None = None) -> object:
    return wait(waiter, None if timeout is None else min(timeout, 0.02))


def run_application(request: dict) -> None:
    """Run the application in this process, as if Python had just been started for it."""
    os.environ.clear()
    os.environ.update(request["env"])
    # Those which exist belong to this process's own files, not to the terminal.
    sys.stdin = sys.__stdin__ = open(0, encoding="utf-8")  # noqa: SIM115
    sys.stdout = sys.__stdout__ = open(1, "w", buffering=1, encoding="utf-8")  # noqa: SIM115
    sys.stderr = sys.__stderr__ = open(2, "w", buffering=1, encoding="utf-8")  # noqa: SIM115
    with contextlib.suppress(ImportError):
        import coverage

        # Measure this process on its own, if the one it was forked from is measured.
        if (inherited := coverage.Coverage.current()) is not None:
            inherited.stop()
            coverage.process_startup(force=True)
    # The programs the application starts are the tests' own. Measuring them too would only make them slower to start.
    os.environ.pop("COVERAGE_PROCESS_START", None)
    os.environ.pop("COVERAGE_PROCESS_CONFIG", None)

    shorten_start_wait()
    sys.argv = [request["application"]]
    runpy.run_path(request["application"], run_name="__main__")


def run_session(request: dict, terminal: int) -> None:
    """Make this process the leader of a new session on the terminal, and run the shell and the application in it."""
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    os.setsid()
    fcntl.ioctl(terminal, termios.TIOCSCTTY, 0)
    for descriptor in range(3):
        os.dup2(terminal, descriptor)
    os.close(terminal)
    if request["shell"] is not None and (request["job"] is None or os.fork()):
        os.execve(request["shell"], ["bash", "--noprofile", "--norc", "-i"], request["env"])
    with open(request["application_pid"], "w") as application_pid:
        application_pid.write(str(os.getpid()))
    if request["shell"] is None:
        # What a program finds which an interactive bash replaced itself with: see "exec" in the bash manual.
        for signum in (signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU):
            signal.signal(signum, signal.SIG_IGN)
    else:
        # A process of the job bash starts writes its ID, and then waits until this process has closed the second pipe, which
        # it does however it ends. A wrapper may have started that process, so ask for its group.
        with open(request["job"]) as job:
            group = os.getpgid(int(job.read()))
        os.open(request["ended"], os.O_WRONLY)
        os.setpgid(0, group)
    run_application(request)


def main() -> None:
    """Start a session for each request, and answer with its leader's process ID, until the socket closes."""
    requests = socket.socket(fileno=int(sys.argv[1]))
    # Load what cmd2 imports as it makes its first application, so that no session has to.
    Cmd(allow_cli_args=False)
    gc.collect()
    gc.freeze()
    # Nothing here waits for the sessions, so leave no zombies.
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    while True:
        path, descriptors, _, _ = socket.recv_fds(requests, 4096, 1)
        if not path:
            return
        leader = os.fork()
        if not leader:
            requests.close()
            with open(path, encoding="utf-8") as request:
                run_session(json.load(request), descriptors[0])
            return
        os.close(descriptors[0])
        requests.sendall(str(leader).encode())


if __name__ == "__main__":
    main()
