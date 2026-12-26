"""Unit testing for cmd2/utils.py module."""

import contextlib
import errno
import math
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import (
    mock,
)

import pytest

import cmd2.utils as cu

from .conftest import make_exes

HELLO_WORLD = "Hello, world!"

# A child process that uses the standard library alone starts several times sooner without the site module.
PYTHON = (sys.executable, "-I", "-S")


def _pipe_capacity(fd: int) -> int:
    """Return the pipe capacity, falling back to the macOS/BSD maximum where it cannot be queried."""
    import fcntl

    return fcntl.fcntl(fd, fcntl.F_GETPIPE_SZ) if hasattr(fcntl, "F_GETPIPE_SZ") else 65536


def test_remove_duplicates_no_duplicates() -> None:
    no_dups = [5, 4, 3, 2, 1]
    assert cu.remove_duplicates(no_dups) == no_dups


def test_remove_duplicates_with_duplicates() -> None:
    duplicates = [1, 1, 2, 3, 9, 9, 7, 8]
    assert cu.remove_duplicates(duplicates) == [1, 2, 3, 9, 7, 8]


def test_alphabetical_sort() -> None:
    my_list = ["café", "µ", "A", "micro", "unity", "cafeteria"]
    assert cu.alphabetical_sort(my_list) == ["A", "cafeteria", "café", "micro", "unity", "µ"]
    my_list = ["a3", "a22", "A2", "A11", "a1"]
    assert cu.alphabetical_sort(my_list) == ["a1", "A11", "A2", "a22", "a3"]


def test_try_int_or_force_to_lower_case() -> None:
    str1 = "17"
    assert cu.try_int_or_force_to_lower_case(str1) == 17
    str1 = "ABC"
    assert cu.try_int_or_force_to_lower_case(str1) == "abc"
    str1 = "X19"
    assert cu.try_int_or_force_to_lower_case(str1) == "x19"
    str1 = ""
    assert cu.try_int_or_force_to_lower_case(str1) == ""


def test_natural_keys() -> None:
    my_list = ["café", "µ", "A", "micro", "unity", "x1", "X2", "X11", "X0", "x22"]
    my_list.sort(key=cu.natural_keys)
    assert my_list == ["A", "café", "micro", "unity", "X0", "x1", "X2", "X11", "x22", "µ"]
    my_list = ["a3", "a22", "A2", "A11", "a1"]
    my_list.sort(key=cu.natural_keys)
    assert my_list == ["a1", "A2", "a3", "A11", "a22"]


def test_natural_sort() -> None:
    my_list = ["café", "µ", "A", "micro", "unity", "x1", "X2", "X11", "X0", "x22"]
    assert cu.natural_sort(my_list) == ["A", "café", "micro", "unity", "X0", "x1", "X2", "X11", "x22", "µ"]
    my_list = ["a3", "a22", "A2", "A11", "a1"]
    assert cu.natural_sort(my_list) == ["a1", "A2", "a3", "A11", "a22"]


@pytest.mark.parametrize("use_iterator", [False, True])
def test_quote_specific_tokens_iterable(use_iterator: bool) -> None:
    tokens = ["unchanged", "first token", "second token", "first token"]
    selected = ["first token", "second token"]

    cu.quote_specific_tokens(tokens, iter(selected) if use_iterator else selected)

    assert tokens == ["unchanged", '"first token"', '"second token"', '"first token"']


@pytest.mark.parametrize("use_iterator", [False, True])
def test_unquote_specific_tokens_iterable(use_iterator: bool) -> None:
    tokens = ['"unchanged"', '"first token"', "'second token'", "'first token'"]
    selected = ["first token", "second token"]

    cu.unquote_specific_tokens(tokens, iter(selected) if use_iterator else selected)

    assert tokens == ['"unchanged"', "first token", "second token", "first token"]


@pytest.mark.parametrize("unquote", [False, True])
def test_specific_tokens_one_shot_iterable(unquote: bool) -> None:
    selected = iter(["first token", "second token"])

    class OneShotSelection:
        def __iter__(self) -> Iterator[str]:
            return selected

    if unquote:
        tokens = ['"unchanged"', '"first token"', "'second token'", "'first token'"]
        cu.unquote_specific_tokens(tokens, OneShotSelection())
        assert tokens == ['"unchanged"', "first token", "second token", "first token"]
    else:
        tokens = ["unchanged", "first token", "second token", "first token"]
        cu.quote_specific_tokens(tokens, OneShotSelection())
        assert tokens == ["unchanged", '"first token"', '"second token"', '"first token"']


@pytest.mark.parametrize("use_wrapper", [False, True])
def test_settable_iterator_choices_unhashable(use_wrapper: bool) -> None:
    values = iter([[1], [2]])

    class OneShotChoices:
        def __iter__(self) -> Iterator[list[int]]:
            return values

    obj = SimpleNamespace(value=[])
    setting = cu.Settable("value", list, "Values", obj, choices=OneShotChoices() if use_wrapper else values)

    for value in [[1], [2], [1]]:
        setting.value = value
        assert obj.value == value


def test_settable_choices_remain_mutable() -> None:
    obj = SimpleNamespace(value="first")
    choices = ["first"]
    setting = cu.Settable("value", str, "Values", obj, choices=choices)
    choices.append("second")

    setting.value = "second"

    assert obj.value == "second"


def test_bool_settable_keeps_caller_completion_settings() -> None:
    obj = SimpleNamespace(flag=True)

    def choices_provider(_cmd2_self: object) -> object:
        return None

    def completer(*_args: object) -> object:
        return None

    # A caller's choices_provider must not be replaced by the default
    # true/false provider.
    setting = cu.Settable("flag", bool, "Flag", obj, choices_provider=choices_provider)
    assert setting.choices_provider is choices_provider

    # The default provider must not be added alongside choices or a
    # completer, since completion rejects those combinations.
    setting = cu.Settable("flag", bool, "Flag", obj, choices=[True, False])
    assert setting.choices == [True, False]
    assert setting.choices_provider is None

    setting = cu.Settable("flag", bool, "Flag", obj, completer=completer)
    assert setting.completer is completer
    assert setting.choices_provider is None

    # Control: with no completion setting of their own, a bool settable
    # still gets the default true/false provider and to_bool conversion.
    setting = cu.Settable("flag", bool, "Flag", obj)
    assert setting.choices_provider is not None
    setting.value = "false"
    assert obj.flag is False


@pytest.fixture
def stdout_sim():
    return cu.StdSim(sys.stdout, echo=True)


def test_stdsim_write_str(stdout_sim) -> None:
    my_str = "Hello World"
    stdout_sim.write(my_str)
    assert stdout_sim.getvalue() == my_str


def test_stdsim_write_bytes(stdout_sim) -> None:
    b_str = b"Hello World"
    with pytest.raises(TypeError):
        stdout_sim.write(b_str)


def test_stdsim_buffer_write_bytes(stdout_sim) -> None:
    b_str = b"Hello World"
    stdout_sim.buffer.write(b_str)
    assert stdout_sim.getvalue() == b_str.decode()
    assert stdout_sim.getbytes() == b_str


def test_stdsim_buffer_write_str(stdout_sim) -> None:
    my_str = "Hello World"
    with pytest.raises(TypeError):
        stdout_sim.buffer.write(my_str)


def test_stdsim_read(stdout_sim) -> None:
    my_str = "Hello World"
    stdout_sim.write(my_str)
    # getvalue() returns the value and leaves it unaffected internally
    assert stdout_sim.getvalue() == my_str
    # read() returns the value and then clears the internal buffer
    assert stdout_sim.read() == my_str
    assert stdout_sim.getvalue() == ""

    stdout_sim.write(my_str)

    assert stdout_sim.getvalue() == my_str
    assert stdout_sim.read(2) == my_str[:2]
    assert stdout_sim.getvalue() == my_str[2:]


def test_stdsim_read_bytes(stdout_sim) -> None:
    b_str = b"Hello World"
    stdout_sim.buffer.write(b_str)
    # getbytes() returns the value and leaves it unaffected internally
    assert stdout_sim.getbytes() == b_str
    # read_bytes() returns the value and then clears the internal buffer
    assert stdout_sim.readbytes() == b_str
    assert stdout_sim.getbytes() == b""


def test_stdsim_clear(stdout_sim) -> None:
    my_str = "Hello World"
    stdout_sim.write(my_str)
    assert stdout_sim.getvalue() == my_str
    stdout_sim.clear()
    assert stdout_sim.getvalue() == ""


def test_stdsim_getattr_exist(stdout_sim) -> None:
    # Here the StdSim getattr is allowing us to access methods within StdSim
    my_str = "Hello World"
    stdout_sim.write(my_str)
    val_func = stdout_sim.getvalue
    assert val_func() == my_str


def test_stdsim_getattr_noexist(stdout_sim) -> None:
    # Here the StdSim getattr is allowing us to access methods defined by the inner stream
    assert not stdout_sim.isatty()


def test_stdsim_pause_storage(stdout_sim) -> None:
    # Test pausing storage for string data
    my_str = "Hello World"

    stdout_sim.pause_storage = False
    stdout_sim.write(my_str)
    assert stdout_sim.read() == my_str

    stdout_sim.pause_storage = True
    stdout_sim.write(my_str)
    assert stdout_sim.read() == ""

    # Test pausing storage for binary data
    b_str = b"Hello World"

    stdout_sim.pause_storage = False
    stdout_sim.buffer.write(b_str)
    assert stdout_sim.readbytes() == b_str

    stdout_sim.pause_storage = True
    stdout_sim.buffer.write(b_str)
    assert stdout_sim.getbytes() == b""


def test_stdsim_line_buffering(base_app) -> None:
    # This exercises the case of writing binary data that contains new lines/carriage returns to a StdSim
    # when line buffering is on. The output should immediately be flushed to the underlying stream.
    import os
    import tempfile

    with tempfile.NamedTemporaryFile(mode="wt") as file:
        file.line_buffering = True

        stdsim = cu.StdSim(file, echo=True)
        saved_size = os.path.getsize(file.name)

        bytes_to_write = b"hello\n"
        stdsim.buffer.write(bytes_to_write)
        assert os.path.getsize(file.name) == saved_size + len(bytes_to_write)
        saved_size = os.path.getsize(file.name)

        bytes_to_write = b"hello\r"
        stdsim.buffer.write(bytes_to_write)
        assert os.path.getsize(file.name) == saved_size + len(bytes_to_write)


def fake_kernel32(input_code_page: int, output_code_page: int) -> mock.Mock:
    """The console code page calls of the Windows API, for a console whose code pages start as given.

    Its code_pages are the current input and output code pages, and changes records them after each change.
    """
    kernel32 = mock.Mock(code_pages=(input_code_page, output_code_page), changes=[])

    def setter(index: int):
        def set_code_page(code_page: int) -> int:
            code_pages = list(kernel32.code_pages)
            code_pages[index] = code_page
            kernel32.code_pages = tuple(code_pages)
            kernel32.changes.append(kernel32.code_pages)
            return 1

        return set_code_page

    kernel32.GetConsoleCP.side_effect = lambda: kernel32.code_pages[0]
    kernel32.GetConsoleOutputCP.side_effect = lambda: kernel32.code_pages[1]
    kernel32.SetConsoleCP.side_effect = setter(0)
    kernel32.SetConsoleOutputCP.side_effect = setter(1)
    return kernel32


def test_utf8_console_while_a_pipe_runs() -> None:
    """Console programs such as more decode with the console's code page, and UTF-8 tools with UTF-8.

    With the console set to UTF-8, the code page 65001, both read cmd2's UTF-8 correctly. The
    console's own code pages come back afterward, even when the pipe fails.
    """
    kernel32 = fake_kernel32(850, 437)
    console = cu._Utf8Console(kernel32)

    def failing_pipe() -> None:
        with console():
            assert kernel32.code_pages == (65001, 65001)
            raise RuntimeError("pipe failed")

    with pytest.raises(RuntimeError, match="pipe failed"):
        failing_pipe()
    assert kernel32.code_pages == (850, 437)


def test_utf8_console_restores_once_the_last_pipe_ends() -> None:
    """Pipes overlap, such as one nested in a command whose own output is piped. The first to end must not restore."""
    kernel32 = fake_kernel32(437, 437)
    console = cu._Utf8Console(kernel32)
    with console():
        with console():
            pass
        assert kernel32.code_pages == (65001, 65001)
    assert kernel32.changes == [(65001, 437), (65001, 65001), (437, 65001), (437, 437)]
    # And again for the next pipe
    with console():
        assert kernel32.code_pages == (65001, 65001)
    assert kernel32.code_pages == (437, 437)


@pytest.mark.parametrize(
    ("input_code_page", "output_code_page"),
    [
        # No console attached
        (0, 0),
        # chcp 65001
        (65001, 65001),
    ],
)
def test_utf8_console_leaves_a_console_it_need_not_change(input_code_page, output_code_page) -> None:
    kernel32 = fake_kernel32(input_code_page, output_code_page)
    with cu._Utf8Console(kernel32)():
        pass
    assert kernel32.changes == []


@pytest.mark.skipif(sys.platform == "win32", reason="Only Windows has console code pages")
def test_utf8_console_does_nothing_elsewhere() -> None:
    with cu._utf8_console():
        pass


@pytest.fixture
def pr_none():
    import subprocess

    # Start a long running process so we have time to run tests on it before it finishes
    # Put the new process into a separate group so its signal are isolated from ours
    kwargs = {}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    # The child restores the default SIGINT action so that, like `sleep`, it dies with -SIGINT on POSIX
    child_code = "import signal, time; signal.signal(signal.SIGINT, signal.SIG_DFL); print('ready', flush=True); time.sleep(5)"
    proc = subprocess.Popen([*PYTHON, "-c", child_code], stdout=subprocess.PIPE, **kwargs)

    # Wait for the child to report that it is running before returning it to a test. Signaling a Windows console
    # process before it has finished initializing makes it fail with STATUS_DLL_INIT_FAILED (0xc0000142) and pop up
    # an "Application Error" dialog that blocks the test run until someone clicks OK.
    assert proc.stdout.readline().strip() == b"ready"
    return cu.ProcReader(proc, sys.stdout, sys.stderr)


def leads_own_group():
    """Patch os.getpgid so that every process, including a mock's made-up one, leads its own group, as cmd2's pipes do."""
    return mock.patch("os.getpgid", side_effect=lambda pid: pid)


def test_proc_reader_send_sigint(pr_none) -> None:
    assert pr_none._proc.poll() is None
    pr_none.send_sigint()
    pr_none.wait()
    ret_code = pr_none._proc.poll()

    # Make sure a SIGINT killed the process
    if sys.platform.startswith("win"):
        assert ret_code is not None
    else:
        assert ret_code == -signal.SIGINT


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_proc_reader_does_not_resignal_its_own_group(pr_none) -> None:
    try:
        with mock.patch("os.getpgrp", return_value=pr_none._proc.pid), mock.patch("os.killpg") as killpg:
            pr_none.send_sigint()
        killpg.assert_not_called()
    finally:
        pr_none.terminate()
        pr_none.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_proc_reader_sigint_to_a_group_cmd2_may_not_signal() -> None:
    reader = cu.ProcReader(mock.Mock(pid=os.getpid() + 1, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    with (
        mock.patch("os.getpgid", return_value=reader._proc.pid),
        mock.patch("os.killpg", side_effect=PermissionError) as killpg,
    ):
        reader.send_sigint()
    killpg.assert_called_once_with(reader._proc.pid, signal.SIGINT)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("producer", ["none", "reaped"])
def test_proc_reader_sigint_after_pipeline_exit(producer) -> None:
    """Once the pipeline is gone, its ID may belong to another process group. Signal nothing."""
    reader = cu.ProcReader(mock.Mock(pid=os.getpid() + 1, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    if producer == "reaped":
        cu.ProcReader(
            mock.Mock(pid=os.getpid() + 2, stdout=None, stderr=None, returncode=0), sys.stdout, sys.stderr, pipeline=reader
        )
    with (
        mock.patch("os.getpgid", side_effect=ProcessLookupError),
        mock.patch("os.killpg") as killpg,
    ):
        reader.send_sigint()
    killpg.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_proc_reader_sigint_reaches_group_after_leader_exit() -> None:
    """A shell producer joins the pipeline's group and can outlive the consumer that led it."""
    import subprocess

    # A terminal pipeline leads its own group within our session, so a producer may join it.
    leader = subprocess.Popen([*PYTHON, "-c", "import time; time.sleep(30)"], process_group=0)
    reader = cu.ProcReader(leader, sys.stdout, sys.stderr)
    member_code = (
        "import signal, time; signal.signal(signal.SIGINT, signal.SIG_DFL); print('ready', flush=True); time.sleep(30)"
    )
    member = subprocess.Popen([*PYTHON, "-c", member_code], stdout=subprocess.PIPE, process_group=leader.pid)
    try:
        assert member.stdout is not None
        assert member.stdout.readline().strip() == b"ready"
        # The member joins as a shell producer does.
        cu.ProcReader(
            mock.Mock(pid=member.pid, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr, pipeline=reader
        )
        reader.terminate()
        reader.wait()
        assert leader.returncode == -signal.SIGTERM

        reader.send_sigint()
        assert member.wait(timeout=5) == -signal.SIGINT
    finally:
        member.kill()
        member.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_proc_reader_terminal_group() -> None:
    proc = mock.Mock(pid=4242, returncode=None, stdout=None, stderr=None)
    assert cu.ProcReader(proc, sys.stdout, sys.stderr)._terminal_group is None

    # No watcher, which would reap the made-up process
    with mock.patch("os.tcgetpgrp", return_value=os.getpgrp()), mock.patch.object(cu.ProcReader, "_wait_for_job"):
        reader = cu.ProcReader(proc, sys.stdout, sys.stderr, terminal_fd=0)
    assert reader._terminal_group == proc.pid
    proc.returncode = 0
    assert reader._terminal_group is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_proc_reader_waits_for_a_terminal_pipeline_on_its_own() -> None:
    """ProcReader is public. Its wait() must work with terminal_fd alone, without cmd2's job control set up too."""
    import subprocess

    child = subprocess.Popen([*PYTHON, "-c", "import sys; sys.exit(3)"], process_group=0)
    with (
        mock.patch("os.tcgetpgrp", return_value=os.getpgrp()),
        mock.patch.object(cu.ProcReader, "_set_foreground_group"),
    ):
        reader = cu.ProcReader(child, sys.stdout, sys.stderr, terminal_fd=10)
        waiter = threading.Thread(target=reader.wait, daemon=True)
        waiter.start()
        waiter.join(5)
    assert not waiter.is_alive()
    assert child.returncode == 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_proc_reader_waits_for_a_producer_in_a_pipeline_on_its_own() -> None:
    """ProcReader is public. Its wait() must work with pipeline alone, and still capture the producer's output."""
    import io
    import subprocess

    pipeline = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    # Not a Python child: under coverage, one may write a CoverageWarning to stderr as it starts.
    child = subprocess.Popen(["/bin/sh", "-c", "printf captured >&2; exit 4"], stderr=subprocess.PIPE)
    stderr = cu.StdSim(io.StringIO())
    reader = cu.ProcReader(child, sys.stdout, stderr, pipeline=pipeline)
    waiter = threading.Thread(target=reader.wait, daemon=True)
    waiter.start()
    waiter.join(5)
    assert not waiter.is_alive()
    assert child.returncode == 4
    assert stderr.getvalue() == "captured"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
@pytest.mark.parametrize("producer", ["writer", "child"])
def test_pipeline_writer_delivers_more_than_the_pipe_holds(producer) -> None:
    """Both cmd2's writes and a child inheriting the descriptor must wait for a slow consumer.

    A shell producer gets the descriptor itself, so it must stay blocking: a child that
    inherits O_NONBLOCK fails with EAGAIN once the pipe is full.
    """
    import subprocess
    import threading

    payload = b"x" * 1024 * 1024
    read_fd, write_fd = os.pipe()
    received = bytearray()

    def drain() -> None:
        while chunk := os.read(read_fd, 65536):
            received.extend(chunk)
            time.sleep(0.001)

    reader = mock.Mock(_lend_terminal=contextlib.nullcontext)
    writer = cu._PipelineWriter(write_fd, reader)
    consumer = threading.Thread(target=drain)
    consumer.start()
    try:
        if producer == "writer":
            assert writer.write(payload) == len(payload)
        else:
            child = subprocess.run(
                [*PYTHON, "-c", f"import sys; sys.stdout.buffer.write(b'x' * {len(payload)})"],
                stdout=writer.fileno(),
                stderr=subprocess.PIPE,
                check=False,
            )
            assert child.returncode == 0, child.stderr.decode()
    finally:
        writer.close()
        consumer.join()
        os.close(read_fd)
    assert bytes(received) == payload


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
@pytest.mark.parametrize("pauses", [False, True])
def test_pipeline_writer_relay_lends_only_while_a_producer_waits(pauses) -> None:
    """Output a child writes to fileno() is relayed. The consumer gets the terminal only while the child is blocked.

    A consumer such as less stops reading the pipe until it can read the keyboard. A child that
    has filled the relay's pipe waits on it, so the relay lends the terminal. Once no child is
    waiting, command code gets the terminal back, whether or not the consumer has read all
    its output yet. That is as between cmd2's own writes.
    """
    import subprocess
    import threading

    read_fd, write_fd = os.pipe()
    capacity = _pipe_capacity(write_fd)
    # More than the relay and both pipes hold, so the child blocks until the consumer reads. What remains after the consumer's
    # first read fits, so the child can then finish. It is also more than the consumer's pipe holds, so part of it is still
    # in the relay when cmd2 writes after it.
    payload = b"x" * (2 * capacity + 2 * cu._RELAY_CHUNK_SIZE)
    first_read = len(payload) - capacity - 16384 if pauses else len(payload)
    received = bytearray()
    lent = threading.Event()
    paused = threading.Event()
    resume = threading.Event()
    lends = []

    @contextlib.contextmanager
    def _lend_terminal():
        lends.append(1)
        lent.set()
        try:
            yield
        finally:
            lends.pop()

    def drain() -> None:
        # Like a pager waiting for a key, drain nothing until lent the terminal. Then read a page, or all of it, and wait for
        # the next key. Neither wait has a timeout, which would let a slow test read ahead unnoticed: the test's cleanup
        # releases both.
        lent.wait()
        while len(received) < first_read:
            chunk = os.read(read_fd, min(65536, first_read - len(received)))
            if not chunk:
                # End of file arrives only once the test's cleanup closes the writer. Reaching it here means the output fell
                # short, so stop instead of spinning on empty reads.
                return
            received.extend(chunk)
        paused.set()
        resume.wait()
        while chunk := os.read(read_fd, 65536):
            received.extend(chunk)

    writer = cu._PipelineWriter(write_fd, mock.Mock(_lend_terminal=_lend_terminal))
    consumer = threading.Thread(target=drain)
    consumer.start()
    try:
        child = subprocess.run(
            [*PYTHON, "-c", f"import sys; sys.stdout.buffer.write(b'x' * {len(payload)})"],
            stdout=writer.fileno(),
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
        )
        assert child.returncode == 0, child.stderr.decode()
        assert lent.is_set()
        deadline = time.monotonic() + 5
        while lends and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not lends
        if pauses:
            # The child can exit before the consumer has read all of its first page, so give it time. Its reads stop at that
            # page until resumed, so the rest is still in the relay.
            assert paused.wait(5), f"the consumer read {len(received)} of its first {first_read} bytes in time"
        # cmd2's own writes follow what the child wrote, which is still pending.
        threading.Timer(0.05, resume.set).start()
        assert writer.write(b"end") == 3
    finally:
        # Release the consumer wherever it waits, so a test that fails before a lend does not hold up the join.
        lent.set()
        resume.set()
        writer.close()
        consumer.join(10)
        os.close(read_fd)
    assert bytes(received) == payload + b"end"
    assert not lends


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
def test_pipeline_writer_relay_lends_only_to_a_consumer_waiting_for_the_terminal() -> None:
    """A slow consumer that never reads the keyboard drains the pipe without a lend.

    A full relay pipe only suggests a waiting producer: one that has just finished can leave it
    full. A lend it does not need would then outlive the producer, and command code that reads the
    terminal next would do so from the background.
    """
    import subprocess
    import threading

    read_fd, write_fd = os.pipe()
    capacity = _pipe_capacity(write_fd)
    # More than the relay and both pipes hold, so the child waits for the consumer.
    payload = b"x" * (2 * capacity + 2 * cu._RELAY_CHUNK_SIZE)
    received = bytearray()
    lends = []

    @contextlib.contextmanager
    def lend_terminal():
        lends.append(1)
        yield

    def drain() -> None:
        # Once the relay's pipe is full and a producer waits on it, read nothing for longer than the 0.1 seconds after which
        # the relay considers a lend.
        deadline = time.monotonic() + 5
        while not (writer._relay and writer._relay._producer_blocked()) and time.monotonic() < deadline:
            time.sleep(0.001)
        stalled.append(time.monotonic() < deadline)
        time.sleep(0.15)
        while chunk := os.read(read_fd, 65536):
            received.extend(chunk)

    stalled = []
    reader = mock.Mock(_lend_terminal=lend_terminal, _consumer_waiting=threading.Event())
    writer = cu._PipelineWriter(write_fd, reader)
    consumer = threading.Thread(target=drain)
    consumer.start()
    try:
        child = subprocess.run(
            [*PYTHON, "-c", f"import sys; sys.stdout.buffer.write(b'x' * {len(payload)})"],
            stdout=writer.fileno(),
            check=False,
            timeout=30,
        )
        assert child.returncode == 0
    finally:
        writer.close()
        consumer.join(30)
        os.close(read_fd)
    assert bytes(received) == payload
    assert stalled == [True]
    assert not lends


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
def test_pipeline_writer_relay_leaves_the_terminal_after_a_producer_finishes() -> None:
    import subprocess

    read_fd, write_fd = os.pipe()
    capacity = _pipe_capacity(write_fd)
    payload = b"x" * (capacity + 4096)
    reader = mock.Mock(_lend_terminal=mock.Mock(side_effect=contextlib.nullcontext))
    writer = cu._PipelineWriter(write_fd, reader)
    try:
        # More than the consumer's pipe holds, but it fits in the relay: the child exits without waiting on the consumer, so
        # the consumer is not lent the terminal.
        subprocess.run(
            [*PYTHON, "-c", f"import sys; sys.stdout.buffer.write(b'x' * {len(payload)})"],
            stdout=writer.fileno(),
            check=True,
        )
        # The relay considers a lend every 0.1 seconds.
        time.sleep(0.12)
        # Nor once the command is done: waiting for the consumer lends it the terminal then.
        writer.close()
        time.sleep(0.12)
        reader._lend_terminal.assert_not_called()
        # A closed writer hands out no descriptor.
        with pytest.raises(ValueError, match="closed file"):
            writer.fileno()
        received = bytearray()
        while chunk := os.read(read_fd, 65536):
            received.extend(chunk)
        assert received == payload
    finally:
        writer.close()
        os.close(read_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
def test_descriptor_relay_counts_output_it_is_reading() -> None:
    """Output the relay has taken out of its pipe, but not yet passed on, is still pending.

    Otherwise cmd2's next write could overtake the end of a subprocess's output.
    """
    import threading

    read_fd, write_fd = os.pipe()
    real_read = os.read
    taken = threading.Event()
    release = threading.Event()

    def slow_read(fd, size):
        data = real_read(fd, size)
        if threading.current_thread().name == "pipe_relay" and data:
            # The output has left the relay's pipe but has not reached the consumer's.
            taken.set()
            release.wait(5)
        return data

    flushed = threading.Event()
    asking = threading.Event()

    def ask() -> None:
        asking.set()
        relay.flush()
        flushed.set()

    # The relay thread must start inside the patch, or it is already in the real read.
    with mock.patch("os.read", side_effect=slow_read):
        relay = cu._DescriptorRelay(write_fd, mock.Mock(_lend_terminal=contextlib.nullcontext))
    try:
        with mock.patch("os.read", side_effect=slow_read):
            os.write(relay.write_fd, b"tail of a subprocess's output")
            assert taken.wait(5)
            asker = threading.Thread(target=ask)
            asker.start()
            assert asking.wait(5)
            # While the output is in the relay's hands, flush() must wait for it.
            assert not flushed.wait(0.05)
            release.set()
            # Once released, the relay passes the output on, and flush() returns.
            assert flushed.wait(5)
            asker.join(5)
    finally:
        release.set()
        relay.close_write_fd()
        assert real_read(read_fd, 100) == b"tail of a subprocess's output"
        os.close(read_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
def test_descriptor_relay_that_finished_has_nothing_pending() -> None:
    """Once every producer has closed the relay's pipe, the relay finishes and closes it, and nothing is left to wait for."""
    read_fd, write_fd = os.pipe()
    relay = cu._DescriptorRelay(write_fd, mock.Mock(_lend_terminal=contextlib.nullcontext))
    try:
        relay.close_write_fd()
        # The relay closes the consumer's pipe as it finishes.
        assert os.read(read_fd, 1) == b""
        deadline = time.monotonic() + 5
        while not relay._done and time.monotonic() < deadline:
            time.sleep(0.01)
        assert relay._done
        relay.flush()
    finally:
        os.close(read_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
@pytest.mark.parametrize("relaying", [False, True])
def test_pipeline_writer_lends_every_write_once_a_relay_exists(relaying) -> None:
    """The relay's thread writes to the consumer's pipe too. It could fill the pipe between a check for room and a write.

    So once a relay exists, even a write the pipe has room for is made with the terminal lent,
    in case it blocks. Without one, such a write needs no lend.
    """
    read_fd, write_fd = os.pipe()
    lends = []

    @contextlib.contextmanager
    def lend_terminal():
        lends.append(1)
        yield

    writer = cu._PipelineWriter(write_fd, mock.Mock(_lend_terminal=lend_terminal))
    try:
        if relaying:
            writer.fileno()
        assert writer.write(b"fits") == 4
        assert lends == ([1] if relaying else [])
    finally:
        writer.close()
        assert os.read(read_fd, 100) == b"fits"
        os.close(read_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
@pytest.mark.parametrize("interrupted_chunk", [1, 2])
def test_pipeline_writer_reports_what_it_wrote_before_ctrl_c(interrupted_chunk) -> None:
    """Ctrl-C can interrupt a write between two chunks, once some of them are in the pipe already.

    BufferedWriter takes an exception to mean that nothing was written, and would send its
    whole buffer again as it closes: the consumer would get that output twice. Ctrl-C must
    still cancel the command. Before the first chunk, nothing was written, and it just does.
    """
    import io
    import select

    read_fd, write_fd = os.pipe()
    payload = bytes(range(256)) * (3 * select.PIPE_BUF // 256)
    real_write = os.write
    chunks = []

    def write(fd, data):
        chunks.append(len(data))
        if len(chunks) == interrupted_chunk:
            # cmd2's SIGINT handler raises as the write goes on to this chunk.
            raise KeyboardInterrupt
        return real_write(fd, data)

    stream = io.BufferedWriter(
        cu._PipelineWriter(write_fd, mock.Mock(_lend_terminal=contextlib.nullcontext)), buffer_size=len(payload) + 1
    )
    stream.write(payload)
    with mock.patch("os.write", side_effect=write), pytest.raises(KeyboardInterrupt):
        stream.flush()
    stream.close()
    received = b""
    while chunk := os.read(read_fd, 65536):
        received += chunk
    os.close(read_fd)
    assert received == payload


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
def test_pipeline_writer_starts_one_relay_for_producers_started_at_once() -> None:
    """Threads can start producers at the same time. They must share one relay.

    A second relay would replace the first, whose descriptor close() then never closes. The
    consumer would never see EOF, and waiting for it would hang cmd2.
    """
    import threading

    read_fd, write_fd = os.pipe()
    writer = cu._PipelineWriter(write_fd, mock.Mock(_lend_terminal=contextlib.nullcontext))
    real_relay = cu._DescriptorRelay
    relays = []
    starting = threading.Event()

    def slow_relay(*args):
        relays.append(1)
        starting.set()
        # Leave the other thread time to ask for the descriptor too.
        time.sleep(0.05)
        return real_relay(*args)

    descriptors = []
    with mock.patch.object(cu, "_DescriptorRelay", side_effect=slow_relay):
        first = threading.Thread(target=lambda: descriptors.append(writer.fileno()))
        first.start()
        assert starting.wait(5)
        second = threading.Thread(target=lambda: descriptors.append(writer.fileno()))
        second.start()
        first.join(5)
        second.join(5)
    try:
        assert len(relays) == 1
        assert len(descriptors) == 2
        assert descriptors[0] == descriptors[1]
    finally:
        writer.close()
        os.close(read_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
def test_pipeline_writer_gives_a_joining_producer_the_consumers_pipe_after_relayed_output() -> None:
    """A shell producer that joins the pipeline writes to the consumer's pipe itself, after what went through the relay."""
    read_fd, write_fd = os.pipe()
    writer = cu._PipelineWriter(write_fd, mock.Mock(_lend_terminal=contextlib.nullcontext))
    try:
        # Something already created the relay and wrote through it.
        os.write(writer.fileno(), b"relayed ")
        producer_fd = writer.producer_fileno()
        assert producer_fd != writer.fileno()
        os.write(producer_fd, b"direct")
    finally:
        writer.close()
    received = b""
    while chunk := os.read(read_fd, 65536):
        received += chunk
    os.close(read_fd)
    assert received == b"relayed direct"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
def test_pipeline_writer_relay_passes_consumer_exit_to_the_producer() -> None:
    import subprocess

    read_fd, write_fd = os.pipe()
    writer = cu._PipelineWriter(write_fd, mock.Mock(_lend_terminal=contextlib.nullcontext))
    try:
        os.close(read_fd)
        # The child would block forever on a full pipe if the relay kept reading nothing out.
        child = subprocess.run(
            [*PYTHON, "-c", "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)"],
            stdout=writer.fileno(),
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
        assert child.returncode != 0
        # With the relay gone, cmd2's own writes see the consumer's exit too.
        with pytest.raises(BrokenPipeError):
            writer.write(b"more")
    finally:
        with contextlib.suppress(BrokenPipeError):
            writer.close()


def test_proc_reader_terminate(pr_none) -> None:
    assert pr_none._proc.poll() is None
    pr_none.terminate()

    wait_start = time.monotonic()
    pr_none.wait()
    wait_finish = time.monotonic()

    # Make sure the process exited before sleep of 5 seconds finished
    # 3 seconds accounts for some delay but is long enough for the process to exit
    assert wait_finish - wait_start < 3

    ret_code = pr_none._proc.poll()
    if sys.platform.startswith("win"):
        assert ret_code is not None
    else:
        assert ret_code == -signal.SIGTERM


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("already_exited", [False, True])
def test_proc_reader_terminate_terminal_job(already_exited) -> None:
    proc = mock.Mock(stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    with mock.patch("os.kill", side_effect=ProcessLookupError if already_exited else None) as kill:
        reader.terminate()
    kill.assert_called_once_with(proc.pid, signal.SIGTERM)
    # Only the job watcher may reap this process; Popen.terminate() would poll it.
    proc.terminate.assert_not_called()
    proc.poll.assert_not_called()
    proc.wait.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_does_not_signal_a_reaped_pipeline() -> None:
    """Once the watcher has reaped the pipeline, its process ID may already belong to an unrelated process."""
    reader = cu.ProcReader(mock.Mock(pid=os.getpid() + 1, stdout=None, stderr=None, returncode=0), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    with mock.patch("os.getpgid") as getpgid, mock.patch("os.killpg") as killpg, mock.patch("os.kill") as kill:
        reader.send_sigint()
        reader.terminate()
    getpgid.assert_not_called()
    killpg.assert_not_called()
    kill.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("stop_signal", ["SIGTTIN", "SIGTTOU"])
@pytest.mark.parametrize("expired_handoff", [False, True])
def test_proc_reader_resumes_terminal_access_after_handoff(stop_signal, expired_handoff) -> None:
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    reader._terminal_available.set()
    stopped_status = (getattr(signal, stop_signal) << 8) | 0x7F
    handoffs = iter([False, True] if expired_handoff else [True])

    def handoff(timeout):
        assert timeout == 0.1
        # The consumer is stopped, waiting for the terminal.
        assert reader._consumer_waiting.is_set()
        if next(handoffs):
            reader._terminal_available.set()
        else:
            reader._terminal_available.clear()
        return True

    with (
        leads_own_group(),
        mock.patch(
            "os.waitpid",
            side_effect=[(proc.pid, stopped_status), *([(0, 0)] * (2 if expired_handoff else 1)), (proc.pid, 0)],
        ),
        mock.patch("os.tcgetpgrp", return_value=proc.pid),
        mock.patch.object(reader, "_set_foreground_group") as foreground,
        mock.patch.object(reader._terminal_available, "wait", side_effect=handoff) as available,
        mock.patch("os.killpg") as killpg,
        mock.patch("signal.raise_signal") as stop,
    ):
        reader._wait_for_job(10)
    assert available.call_count == (2 if expired_handoff else 1)
    killpg.assert_called_once_with(proc.pid, signal.SIGCONT)
    stop.assert_not_called()
    # The lend is still active: its holder returns the terminal, not the watcher.
    foreground.assert_not_called()
    assert proc.returncode == 0
    assert reader._process_done.is_set()
    # Continued, it no longer waits.
    assert not reader._consumer_waiting.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize(
    ("waits", "hung_up", "returncode"),
    [
        # The application ignores SIGCHLD, so the system reaps the pipeline itself.
        pytest.param([ChildProcessError(errno.ECHILD, "no child")], False, 0, id="sigchld-ignored"),
        # The terminal hangs up as the watcher relays a stop. "stopped" stands for a Ctrl-Z stop status: parameters are built
        # at collection, where Windows has no SIGTSTP.
        pytest.param(["stopped", (123, 2 << 8)], True, 2, id="hangup"),
        pytest.param(["stopped", ChildProcessError()], True, 0, id="hangup-sigchld-ignored"),
        # The terminal hangs up as the watcher hands it to a consumer stopped waiting for it. "waiting" stands for its SIGTTIN
        # stop status.
        pytest.param(["waiting", (0, 0), (123, 2 << 8)], True, 2, id="hangup-consumer-waiting"),
        pytest.param(["waiting", (0, 0), ChildProcessError()], True, 0, id="hangup-consumer-waiting-sigchld-ignored"),
    ],
)
@pytest.mark.parametrize("signal_error", [ProcessLookupError, PermissionError])
def test_proc_reader_watcher_always_records_an_exit(waits, hung_up, returncode, signal_error) -> None:
    """If the watcher cannot do its job, it must still set a return code, or cmd2 treats the pipeline as running.

    On macOS, signaling a group whose only process is a zombie fails with EPERM.
    """
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    # As while job control runs, cmd2's own handler takes the relay.
    reader._stop_handler = signal.getsignal(signal.SIGTSTP)
    # A write lends the terminal, so a consumer stopped waiting for it gets it.
    reader._terminal_available.set()
    stop_signals = {"stopped": signal.SIGTSTP, "waiting": signal.SIGTTIN}
    waits = [(proc.pid, (stop_signals[wait] << 8) | 0x7F) if wait in stop_signals else wait for wait in waits]
    with (
        leads_own_group(),
        mock.patch("os.waitpid", side_effect=waits),
        mock.patch("os.tcgetpgrp", side_effect=OSError(errno.EIO, "hung up") if hung_up else None, return_value=456),
        mock.patch("os.killpg", side_effect=signal_error) as killpg,
    ):
        reader._wait_for_job(10)
    assert proc.returncode == returncode
    assert reader._process_done.is_set()
    if hung_up:
        # The pipeline, which may be stopped, is continued before the watcher goes on waiting for it.
        killpg.assert_called_once_with(proc.pid, signal.SIGCONT)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_watcher_skips_a_stop_a_suspension_already_resolved() -> None:
    """Ctrl-Z reaches every process of the job, but only the first stop reported suspends it.

    Another suspension -- cmd2's own, or one a producer's stop set off -- finished after this
    stop was reported, and it continued the whole pipeline as it ended.
    """
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    stopped = (signal.SIGTSTP << 8) | 0x7F
    reports = iter([(proc.pid, stopped), (proc.pid, 0)])

    def waitpid(pid, options):
        report = next(reports)
        if report[1] == stopped:
            reader._suspensions += 1
        return report

    with (
        mock.patch("os.waitpid", side_effect=waitpid),
        mock.patch("os.tcgetpgrp", return_value=456),
        mock.patch("signal.pthread_kill") as relay,
    ):
        reader._wait_for_job(10)
    relay.assert_not_called()
    assert reader._suspensions == 1
    assert proc.returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_producer_wait_when_sigchld_is_ignored() -> None:
    pipeline = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    proc = mock.Mock(pid=789, stdout=None, stderr=None, returncode=None)
    producer = cu.ProcReader(proc, sys.stdout, sys.stderr, pipeline=pipeline)
    with mock.patch("os.waitpid", side_effect=ChildProcessError):
        producer._wait_for_exit()
    assert proc.returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("lent", [False, True])
def test_proc_reader_exit_returns_terminal_unless_lent(lent) -> None:
    """A shell producer in a lent pipeline group may outlive the consumer and still need the terminal."""
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    if lent:
        reader._terminal_available.set()
    with (
        mock.patch("os.waitpid", return_value=(proc.pid, 0)),
        mock.patch("os.tcgetpgrp", return_value=proc.pid),
        mock.patch.object(reader, "_set_foreground_group") as foreground,
    ):
        reader._wait_for_job(10)
    if lent:
        foreground.assert_not_called()
    else:
        foreground.assert_called_once_with(10, reader._original_group)
    assert reader._process_done.is_set()


def test_proc_reader_wait_for_exit_without_terminal() -> None:
    proc = mock.Mock(stdout=None, stderr=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._wait_for_exit(timeout=0.2)
    proc.wait.assert_called_once_with(0.2)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize(
    ("handler_kind", "relayed"), [("default", False), ("default", True), ("ignored", False), ("custom", False)]
)
def test_proc_reader_suspend_restores_signal_handler(handler_kind, relayed) -> None:
    """Ctrl-Z that reached cmd2 directly stops and continues the pipeline too. One the watcher relayed does not."""
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    reader._terminal_available.set()
    previous = {"default": signal.SIG_DFL, "ignored": signal.SIG_IGN, "custom": mock.Mock()}[handler_kind]
    groups = [proc.pid, reader._original_group] if handler_kind == "default" else [reader._original_group]
    with (
        leads_own_group(),
        mock.patch("signal.getsignal", return_value=previous),
        mock.patch("signal.signal") as set_handler,
        mock.patch("signal.raise_signal") as stop,
        mock.patch("os.killpg") as killpg,
        mock.patch("os.tcgetpgrp", side_effect=groups),
        mock.patch.object(reader, "_set_foreground_group") as foreground,
        reader._manage_terminal(),
    ):
        handler = set_handler.call_args.args[1]
        reader._relaying_stop = relayed
        handler(signal.SIGTSTP, None)
        assert reader._job_resumed.is_set()
        assert not reader._relaying_stop
    set_handler.assert_called_with(signal.SIGTSTP, previous)
    foreground.assert_called_with(10, proc.pid)
    if handler_kind == "default":
        own_stop = [mock.call(reader._original_group, signal.SIGTSTP)]
        if relayed:
            assert killpg.call_args_list == own_stop
        else:
            assert killpg.call_args_list == [
                mock.call(proc.pid, signal.SIGSTOP),
                *own_stop,
                mock.call(proc.pid, signal.SIGCONT),
            ]
            # A stop reported before this suspension ended is left alone.
            assert reader._suspensions == 1
        assert not reader._suspension_lock.locked()
        stop.assert_called_once_with(signal.SIGTSTP)
        assert set_handler.call_args_list == [
            mock.call(signal.SIGTSTP, handler),
            mock.call(signal.SIGTSTP, signal.SIG_IGN),
            mock.call(signal.SIGTSTP, signal.SIG_DFL),
            mock.call(signal.SIGTSTP, handler),
            mock.call(signal.SIGTSTP, previous),
        ]
    else:
        killpg.assert_not_called()
        stop.assert_not_called()
        if handler_kind == "custom":
            previous.assert_called_once_with(signal.SIGTSTP, None)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_watcher_relays_a_stop_after_a_suspension_it_never_saw() -> None:
    """A suspension can stop and continue the consumer before the watcher collects the stop.

    The continue then discards the stop report, so the watcher never sees it. It must still
    count that suspension, or it would take the next genuine stop for one the suspension
    already dealt with, and leave the consumer stopped for good.
    """
    import subprocess
    import threading

    child = subprocess.Popen([*PYTHON, "-c", "import time; time.sleep(30)"], process_group=0)
    reader = cu.ProcReader(child, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    # As while job control runs, cmd2's own handler takes the relay.
    reader._stop_handler = signal.getsignal(signal.SIGTSTP)
    real_waitpid = os.waitpid
    calls = []
    waiting_again = threading.Event()
    relayed = threading.Event()

    def waitpid(pid, options):
        calls.append(True)
        if len(calls) == 1:
            # A whole suspension happens before the watcher's first wait, as a direct Ctrl-Z to cmd2 and fg would: the consumer
            # is stopped, then continued.
            os.killpg(child.pid, signal.SIGSTOP)
            time.sleep(0.05)
            os.killpg(child.pid, signal.SIGCONT)
            reader._suspensions += 1
        else:
            # The watcher has collected what the suspension left, and read the count afresh
            waiting_again.set()
        return real_waitpid(pid, options)

    def relay(thread_id, signum):
        relayed.set()
        reader._job_resumed.set()

    try:
        with (
            mock.patch("os.waitpid", side_effect=waitpid),
            mock.patch("os.tcgetpgrp", return_value=456),
            mock.patch.object(reader, "_set_foreground_group"),
            mock.patch("signal.pthread_kill", side_effect=relay),
        ):
            watcher = threading.Thread(target=reader._wait_for_job, args=(10,), daemon=True)
            watcher.start()
            # Any sooner, the suspension's continue could discard this stop, or the first wait could report it against the
            # count from before the suspension.
            assert waiting_again.wait(5)
            # A genuine Ctrl-Z
            os.killpg(child.pid, signal.SIGTSTP)
            assert relayed.wait(5)
    finally:
        child.kill()
        watcher.join(5)
    assert reader._process_done.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_producer_wait_reads_a_continue_as_neither_stop_nor_exit() -> None:
    """The producer's wait asks to hear of continues, to keep its suspension count current."""
    pipeline = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    proc = mock.Mock(pid=321, stdout=None, stderr=None, returncode=None)
    producer = cu.ProcReader(proc, sys.stdout, sys.stderr, pipeline=pipeline)
    # Linux reports a continue as 0xffff, BSDs and macOS as a stop by SIGCONT
    continued = next(status for status in (0xFFFF, (signal.SIGCONT << 8) | 0x7F) if os.WIFCONTINUED(status))
    with (
        mock.patch("os.waitpid", side_effect=[(proc.pid, continued), (proc.pid, 3 << 8)]) as waitpid,
        mock.patch("time.sleep"),
        mock.patch.object(pipeline, "_relay_producer_stop") as relay,
    ):
        producer._wait_for_exit()
    assert waitpid.call_args.args[1] & os.WCONTINUED
    relay.assert_not_called()
    assert proc.returncode == 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_producer_wait_continues_a_stop_after_a_hangup() -> None:
    """The terminal hangs up as a shell producer's stop is relayed. As the pipeline's watcher does, continue the job.

    The stopped producer would otherwise keep the consumer's pipe open, and cmd2 would wait for
    the consumer for good.
    """
    pipeline = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    pipeline._terminal_fd = 10
    pipeline._original_group = 456
    # As while job control runs, cmd2's own handler takes the relay.
    pipeline._stop_handler = signal.getsignal(signal.SIGTSTP)
    proc = mock.Mock(pid=321, stdout=None, stderr=None, returncode=None)
    producer = cu.ProcReader(proc, sys.stdout, sys.stderr, pipeline=pipeline)
    stopped = (signal.SIGTSTP << 8) | 0x7F
    with (
        leads_own_group(),
        mock.patch("os.waitpid", side_effect=[(proc.pid, stopped), (proc.pid, 0)]),
        mock.patch("os.tcgetpgrp", side_effect=OSError(errno.EIO, "hung up")),
        mock.patch("os.killpg") as killpg,
        mock.patch("signal.pthread_kill") as relay,
    ):
        producer._wait_for_exit()
    relay.assert_not_called()
    killpg.assert_called_once_with(pipeline._proc.pid, signal.SIGCONT)
    assert proc.returncode == 0
    # As a suspension does, this continued the whole pipeline, so any stop reported before it is dealt with.
    assert pipeline._suspensions == 1
    assert not pipeline._suspension_lock.locked()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("replacement", ["ignored", "custom"])
def test_proc_reader_continues_a_stop_it_cannot_relay(replacement) -> None:
    """Only cmd2's own SIGTSTP handler resumes a pipeline stopped for a relay.

    Command code may replace that handler, or ignore the signal, while the pipeline runs. A
    relay would then leave the pipeline stopped for good, so the pipeline goes on instead, as
    it does when cmd2 ignores Ctrl-Z.
    """
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    reader._stop_handler = mock.Mock()
    installed = {"ignored": signal.SIG_IGN, "custom": mock.Mock()}[replacement]
    with (
        leads_own_group(),
        mock.patch("signal.getsignal", return_value=installed),
        mock.patch("os.tcgetpgrp", return_value=proc.pid),
        mock.patch.object(reader, "_set_foreground_group") as foreground,
        mock.patch("os.killpg") as killpg,
        mock.patch("signal.pthread_kill") as relay,
    ):
        reader._suspend_with_cmd2(10, seen=0)
    relay.assert_not_called()
    foreground.assert_not_called()
    killpg.assert_called_once_with(proc.pid, signal.SIGCONT)
    # As a suspension does, this continued the whole pipeline, so any stop reported before it is dealt with.
    assert reader._suspensions == 1
    assert not reader._suspension_lock.locked()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_leaves_a_sigtstp_handler_python_cannot_restore() -> None:
    """signal.getsignal() returns None for a handler installed outside Python, such as by an application embedding it.

    Python cannot reinstall such a handler, so job control leaves it in place. It then has no
    handler of its own to take a relay, so a stop in the pipeline's job just continues.
    """
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    with (
        leads_own_group(),
        mock.patch("signal.getsignal", return_value=None),
        mock.patch("signal.signal") as set_handler,
        mock.patch("os.tcgetpgrp", return_value=proc.pid),
        mock.patch("os.killpg") as killpg,
        mock.patch("signal.pthread_kill") as relay,
        reader._manage_terminal(),
    ):
        reader._suspend_with_cmd2(10, seen=0)
    set_handler.assert_not_called()
    relay.assert_not_called()
    killpg.assert_called_once_with(proc.pid, signal.SIGCONT)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_session_leader_spawn_leaves_a_sigtstp_handler_python_cannot_restore() -> None:
    """A handler installed outside Python stays in place: Python could not reinstall it after the spawn."""
    with (
        mock.patch("os.getsid", return_value=os.getpgrp()),
        mock.patch("signal.getsignal", return_value=None),
        mock.patch("signal.signal") as set_handler,
        cu._session_leader_job_stops(),
    ):
        pass
    set_handler.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_session_leader_spawn_holds_off_a_relayed_stop() -> None:
    """A session leader ignores SIGTSTP while it spawns a producer for a pipeline's job.

    A stop the pipeline's watcher relayed to cmd2 meanwhile would be discarded, and the watcher
    would wait for cmd2 to resume for good, with the pipeline stopped. So the relay waits for
    the spawn to finish.
    """
    import threading

    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    handler = mock.Mock()
    reader._stop_handler = handler
    relayed_under = []

    def relay(thread_id, signum):
        relayed_under.append(signal.getsignal(signal.SIGTSTP))
        reader._job_resumed.set()

    previous = signal.signal(signal.SIGTSTP, handler)
    try:
        with (
            mock.patch("os.getsid", return_value=os.getpgrp()),
            mock.patch("os.tcgetpgrp", return_value=reader._original_group),
            mock.patch("os.killpg"),
            mock.patch("signal.pthread_kill", side_effect=relay),
        ):
            with cu._session_leader_job_stops(reader):
                assert signal.getsignal(signal.SIGTSTP) == signal.SIG_IGN
                watcher = threading.Thread(target=reader._suspend_with_cmd2, args=(10, 0))
                watcher.start()
                # Leave the watcher time to relay the stop while SIGTSTP is ignored.
                time.sleep(0.05)
                assert not relayed_under
            watcher.join(5)
    finally:
        signal.signal(signal.SIGTSTP, previous)
    assert relayed_under == [handler]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_suspension_waits_for_one_in_progress() -> None:
    """A stop reported during another suspension waits for it, then needs nothing more: that one continued the pipeline."""
    import threading

    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._original_group = 456
    assert reader._suspension_lock.acquire(blocking=False)

    def finish_suspension():
        # Longer than one of the polls it is awaited in
        time.sleep(0.12)
        reader._suspensions += 1
        reader._suspension_lock.release()

    other = threading.Thread(target=finish_suspension)
    other.start()
    with mock.patch("os.killpg") as killpg, mock.patch("signal.pthread_kill") as relay:
        reader._suspend_with_cmd2(10, seen=0)
    other.join()
    killpg.assert_not_called()
    relay.assert_not_called()
    assert reader._suspensions == 1
    assert not reader._suspension_lock.locked()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_watcher_follows_newer_stops_while_waiting_for_the_terminal() -> None:
    """A consumer continued by a suspension stops again on its next terminal read. That newer stop is the one to handle."""
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    reader._terminal_available.set()
    ttin = (signal.SIGTTIN << 8) | 0x7F
    with (
        leads_own_group(),
        mock.patch("os.waitpid", side_effect=[(proc.pid, ttin), (proc.pid, ttin), (proc.pid, 0)]),
        mock.patch("os.tcgetpgrp", return_value=proc.pid),
        mock.patch("os.killpg") as killpg,
        mock.patch("signal.pthread_kill") as relay,
    ):
        reader._wait_for_job(10)
    # The lend is active, so the consumer is continued to read the terminal.
    killpg.assert_called_once_with(proc.pid, signal.SIGCONT)
    relay.assert_not_called()
    assert proc.returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_direct_suspend_while_another_thread_relays_one() -> None:
    """A Ctrl-Z that reaches cmd2 while another thread relays a stop leaves the pipeline to that thread."""
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    assert reader._suspension_lock.acquire(blocking=False)
    with (
        mock.patch("signal.getsignal", return_value=signal.SIG_DFL),
        mock.patch("signal.signal") as set_handler,
        mock.patch("signal.raise_signal") as stop,
        mock.patch("os.killpg") as sent,
        mock.patch("os.tcgetpgrp", return_value=reader._original_group),
        reader._manage_terminal(),
    ):
        handler = set_handler.call_args.args[1]
        handler(signal.SIGTSTP, None)
        # The relaying thread counts its suspension and releases the lock.
        assert reader._suspensions == 0
        assert reader._suspension_lock.locked()
        reader._suspension_lock.release()
    assert sent.call_args_list == [mock.call(reader._original_group, signal.SIGTSTP)]
    stop.assert_called_once_with(signal.SIGTSTP)
    assert reader._job_resumed.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_watcher_relays_nothing_once_job_control_ends() -> None:
    """If waiting for the pipeline failed, its watcher may outlive job control and see a stop later.

    Relaying it would stop cmd2, whose SIGTSTP handler is back to the default, with nothing to
    resume either. Job control ends only once a suspension in progress has finished.
    """
    import threading

    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    previous = mock.Mock()
    ended = threading.Event()
    with (
        mock.patch("signal.getsignal", return_value=previous),
        mock.patch("signal.signal") as set_handler,
    ):
        job_control = reader._manage_terminal()
        job_control.__enter__()
        # A suspension is in progress.
        assert reader._suspension_lock.acquire(blocking=False)
        ending = threading.Thread(target=lambda: (job_control.__exit__(None, None, None), ended.set()))
        ending.start()
        # Longer than one of the polls the suspension is awaited in
        assert not ended.wait(0.12)
        reader._suspension_lock.release()
        assert ended.wait(5)
        ending.join()
    assert set_handler.call_args_list[-1] == mock.call(signal.SIGTSTP, previous)
    assert reader._detached
    with mock.patch("os.killpg") as killpg, mock.patch("signal.pthread_kill") as relay:
        reader._suspend_with_cmd2(10, seen=reader._suspensions)
    killpg.assert_not_called()
    relay.assert_not_called()


def test_proc_reader_captured_pipeline_needs_no_terminal() -> None:
    reader = cu.ProcReader(mock.Mock(stdout=None, stderr=None), sys.stdout, sys.stderr)
    with reader._manage_terminal(), reader._lend_terminal():
        assert not reader._terminal_available.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_lending_restores_terminal_on_write_error() -> None:
    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456

    def failing_write():
        with reader._lend_terminal():
            assert reader._terminal_available.is_set()
            raise BrokenPipeError

    with (
        mock.patch("os.tcgetpgrp", return_value=123),
        mock.patch.object(reader, "_set_foreground_group") as foreground,
        pytest.raises(BrokenPipeError),
    ):
        failing_write()
    assert not reader._terminal_available.is_set()
    assert foreground.call_args_list == [mock.call(10, 123), mock.call(10, 456)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("inner", ["nested", "thread"])
def test_proc_reader_keeps_the_terminal_lent_until_the_last_lend_ends(inner) -> None:
    """A shorter lend inside a longer one must not take the terminal back early.

    do_shell() lends for as long as a shell producer runs. A pipe write from another thread
    meanwhile lends and returns. If its return took the terminal back, the producer would stop
    with SIGTTIN on its next terminal read, and nothing would resume it.
    """
    import threading

    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456

    def short_lend() -> None:
        with reader._lend_terminal():
            pass

    with (
        mock.patch("os.tcgetpgrp", return_value=123),
        mock.patch.object(reader, "_set_foreground_group") as foreground,
    ):
        with reader._lend_terminal():
            if inner == "nested":
                short_lend()
            else:
                worker = threading.Thread(target=short_lend)
                worker.start()
                worker.join()
            assert reader._terminal_available.is_set()
            assert mock.call(10, 456) not in foreground.call_args_list
        assert not reader._terminal_available.is_set()
        assert foreground.call_args_list[-1] == mock.call(10, 456)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_lends_no_terminal_once_cmd2_runs_in_the_background() -> None:
    """After Ctrl-Z, the shell's bg continues cmd2 in the background, and the shell keeps the terminal.

    With SIGTTOU blocked, a lend could still take it, and the shell could no longer read its
    own terminal. So a lend leaves it. A consumer that needs the terminal then stops, and the
    watcher relays that stop to cmd2's job, which the shell then reports as stopped.
    """
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    reader._stop_handler = signal.getsignal(signal.SIGTSTP)
    shell_group = 999
    ttin = (signal.SIGTTIN << 8) | 0x7F

    def relay(thread_id, signum):
        reader._job_resumed.set()

    with (
        leads_own_group(),
        mock.patch("os.tcgetpgrp", return_value=shell_group),
        mock.patch.object(reader, "_set_foreground_group") as foreground,
        mock.patch("os.waitpid", side_effect=[(proc.pid, ttin), (0, 0), (proc.pid, 0)]),
        mock.patch("os.killpg") as killpg,
        mock.patch("signal.pthread_kill", side_effect=relay) as relayed,
        reader._lend_terminal(),
    ):
        assert reader._terminal_available.is_set()
        reader._wait_for_job(10)
    foreground.assert_not_called()
    relayed.assert_called_once()
    assert killpg.call_args_list == [mock.call(proc.pid, signal.SIGSTOP), mock.call(proc.pid, signal.SIGCONT)]
    assert not reader._terminal_available.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("error_number", [errno.ESRCH, errno.EINVAL, errno.EPERM, errno.EBADF])
def test_proc_reader_handoff_to_disappearing_group(error_number) -> None:
    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456

    def write():
        with reader._lend_terminal():
            assert reader._terminal_available.is_set()

    with (
        mock.patch("os.tcgetpgrp", return_value=456),
        mock.patch.object(reader, "_set_foreground_group", side_effect=OSError(error_number, "handoff failed")),
    ):
        if error_number == errno.EBADF:
            with pytest.raises(OSError, match="handoff failed"):
                write()
        else:
            write()
    assert not reader._terminal_available.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_reaps_killed_consumer_without_another_handoff() -> None:
    proc = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    stopped_status = (signal.SIGTTIN << 8) | 0x7F
    with (
        mock.patch("os.waitpid", side_effect=[(123, stopped_status), (123, signal.SIGKILL)]),
        mock.patch("os.tcgetpgrp", return_value=456),
        mock.patch.object(reader._terminal_available, "wait", return_value=False),
        mock.patch("os.killpg") as killpg,
    ):
        reader._wait_for_job(10)
    assert proc.returncode == -signal.SIGKILL
    assert reader._process_done.is_set()
    killpg.assert_not_called()
    proc.wait.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal pipeline writer")
@pytest.mark.parametrize("returncode", [-signal.SIGINT, 128 + signal.SIGINT, 0])
@pytest.mark.parametrize("protected", [False, True])
def test_pipeline_writer_cancels_interrupted_producer_but_not_protected_code(returncode, protected) -> None:
    """Protected code, such as redirection cleanup, gets BrokenPipeError rather than KeyboardInterrupt."""
    reader = cu.ProcReader(mock.Mock(stdout=None, stderr=None, returncode=returncode), sys.stdout, sys.stderr)
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    expected = KeyboardInterrupt if returncode != 0 and not protected else BrokenPipeError
    with cu._PipelineWriter(write_fd, reader, interruptible=lambda: not protected) as writer, pytest.raises(expected):
        writer.write(b"output")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal pipeline writer")
def test_pipeline_writer_does_not_cancel_a_worker_thread() -> None:
    """Ctrl-C interrupts only the main thread. A worker writing to the pipe gets the BrokenPipeError."""
    import threading

    reader = cu.ProcReader(mock.Mock(stdout=None, stderr=None, returncode=-signal.SIGINT), sys.stdout, sys.stderr)
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    raised = []

    def write() -> None:
        try:
            writer.write(b"output")
        except (BrokenPipeError, KeyboardInterrupt) as error:
            raised.append(type(error))

    with cu._PipelineWriter(write_fd, reader) as writer:
        worker = threading.Thread(target=write)
        worker.start()
        worker.join(5)
    assert raised == [BrokenPipeError]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("producer", [None, "running", "reaped"])
def test_proc_reader_signals_a_reaped_pipeline_only_through_its_producer(producer) -> None:
    """Once the watcher has reaped the consumer, its ID may belong to an unrelated process group.

    Ctrl-Z stops and continues the pipeline's group only through a shell producer that joined
    it and is still running.
    """
    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=0), sys.stdout, sys.stderr)
    if producer is not None:
        cu.ProcReader(
            mock.Mock(pid=789, stdout=None, stderr=None, returncode=None if producer == "running" else 0),
            sys.stdout,
            sys.stderr,
            pipeline=reader,
        )
    with mock.patch("os.getpgid", return_value=123) as getpgid, mock.patch("os.killpg") as killpg:
        signaled = reader._signal_pipeline(signal.SIGSTOP)
    if producer == "running":
        assert signaled
        getpgid.assert_called_once_with(789)
        killpg.assert_called_once_with(123, signal.SIGSTOP)
    else:
        assert not signaled
        killpg.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("reaped", [False, True])
def test_proc_reader_never_signals_its_own_group(reaped) -> None:
    """Stopping or continuing the pipeline must never stop or continue cmd2 itself.

    Other ProcReader callers may share cmd2's group too, and Ctrl-C from the terminal reached
    it already. It is found either through the process or through a producer in its job.
    """
    reader = cu.ProcReader(
        mock.Mock(pid=123, stdout=None, stderr=None, returncode=0 if reaped else None), sys.stdout, sys.stderr
    )
    cu.ProcReader(mock.Mock(pid=789, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr, pipeline=reader)
    with mock.patch("os.getpgid", return_value=os.getpgrp()), mock.patch("os.killpg") as killpg:
        assert not reader._signal_pipeline(signal.SIGSTOP)
        reader.send_sigint()
    killpg.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_lend_keeps_the_exception_in_flight_after_a_hangup() -> None:
    """After a hangup, taking the terminal back fails. That must not replace SIGHUP's SystemExit."""
    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    with (
        mock.patch.object(reader, "_set_foreground_group"),
        # The terminal hangs up during the lend.
        mock.patch("os.tcgetpgrp", side_effect=[reader._original_group, OSError(errno.EIO, "hung up")]),
        pytest.raises(SystemExit),
        reader._lend_terminal(),
    ):
        raise SystemExit(129)
    assert not reader._terminal_available.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_suspend_survives_failed_terminal_handoffs() -> None:
    """A handoff fails once the terminal or the pipeline's group is gone. The Ctrl-Z handler must not raise."""
    reader = cu.ProcReader(mock.Mock(pid=123, stdout=None, stderr=None, returncode=None), sys.stdout, sys.stderr)
    reader._terminal_fd = 10
    reader._original_group = 456
    reader._terminal_available.set()
    with (
        mock.patch("signal.getsignal", return_value=signal.SIG_DFL),
        mock.patch("signal.signal") as set_handler,
        mock.patch("signal.raise_signal") as stop,
        mock.patch("os.killpg"),
        mock.patch("os.tcgetpgrp", side_effect=[reader._proc.pid, reader._original_group]),
        mock.patch.object(reader, "_set_foreground_group", side_effect=OSError(errno.EPERM, "gone")),
        reader._manage_terminal(),
    ):
        handler = set_handler.call_args.args[1]
        handler(signal.SIGTSTP, None)
    stop.assert_called_once_with(signal.SIGTSTP)
    assert reader._job_resumed.is_set()
    assert not reader._suspension_lock.locked()


@pytest.fixture
def context_flag():
    return cu.ContextFlag()


def test_context_flag_bool(context_flag) -> None:
    assert not context_flag
    with context_flag:
        assert context_flag


def test_context_flag_exit_err(context_flag) -> None:
    with pytest.raises(ValueError, match="count has gone below 0"):
        context_flag.__exit__()


def test_context_flag_nests(context_flag) -> None:
    with context_flag:
        with context_flag:
            pass
        assert context_flag
    assert not context_flag


def test_context_flag_stays_set_as_an_inner_block_ends(context_flag) -> None:
    """A Ctrl-C can arrive at any line."""
    seen = []

    def trace(frame, _event, _arg):
        if frame.f_code.co_name == "__exit__":
            seen.append(bool(context_flag))
            return trace
        return None

    original = sys.gettrace()
    with context_flag:
        context_flag.__enter__()
        sys.settrace(trace)
        try:
            context_flag.__exit__()
        finally:
            sys.settrace(original)
    assert len(seen) > 2
    assert all(seen)


def test_context_flag_is_set_while_any_thread_has_it_set(context_flag) -> None:
    held, done = threading.Event(), threading.Event()

    def protect() -> None:
        with context_flag:
            held.set()
            done.wait(5)

    thread = threading.Thread(target=protect)
    thread.start()
    assert held.wait(5)
    with context_flag:
        pass
    assert context_flag
    done.set()
    thread.join()
    assert not context_flag


def test_context_flag_counts_every_thread(context_flag) -> None:
    """A count which threads share can lose a change on free-threaded Python. Ctrl-C was then ignored or let in for good."""
    start = threading.Barrier(4)

    def protect() -> None:
        start.wait(5)
        for _ in range(2000):
            with context_flag:
                assert context_flag

    with ThreadPoolExecutor(4) as pool:
        for future in [pool.submit(protect) for _ in range(4)]:
            future.result()
    assert not context_flag


def test_to_bool_str_true() -> None:
    assert cu.to_bool("true")
    assert cu.to_bool("True")
    assert cu.to_bool("TRUE")
    assert cu.to_bool("tRuE")


def test_to_bool_str_false() -> None:
    assert not cu.to_bool("false")
    assert not cu.to_bool("False")
    assert not cu.to_bool("FALSE")
    assert not cu.to_bool("fAlSe")


def test_to_bool_str_invalid() -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        cu.to_bool("other")


def test_to_bool_bool() -> None:
    assert cu.to_bool(True)
    assert not cu.to_bool(False)


def test_to_bool_int() -> None:
    assert cu.to_bool(1)
    assert cu.to_bool(-1)
    assert not cu.to_bool(0)


def test_to_bool_float() -> None:
    assert cu.to_bool(2.35)
    assert cu.to_bool(0.25)
    assert cu.to_bool(-math.pi)
    assert not cu.to_bool(0)


def test_optional_int_none() -> None:
    assert cu.optional_int(None) is None
    assert cu.optional_int("none") is None
    assert cu.optional_int("None") is None
    assert cu.optional_int("nOnE") is None


def test_optional_int_int() -> None:
    assert cu.optional_int(5) == 5
    assert cu.optional_int("5") == 5
    assert cu.optional_int("-10") == -10


def test_optional_int_invalid() -> None:
    with pytest.raises(ValueError, match="must be an integer or None"):
        cu.optional_int("abc")
    with pytest.raises(ValueError, match="must be an integer or None"):
        cu.optional_int("3.14")
    with pytest.raises(ValueError, match="must be an integer or None"):
        cu.optional_int([])


def test_find_editor_specified() -> None:
    expected_editor = os.path.join("fake_dir", "editor")
    with mock.patch.dict(os.environ, {"EDITOR": expected_editor}):
        editor = cu.find_editor()
    assert editor == expected_editor


def test_find_editor_not_specified() -> None:
    # Use existing path env setting. Something in the editor list should be found.
    editor = cu.find_editor()
    assert editor

    # Overwrite path env setting with invalid path, clear all other env vars so no editor should be found.
    with mock.patch.dict(os.environ, {"PATH": "fake_dir"}, clear=True):
        editor = cu.find_editor()
    assert editor is None


@pytest.mark.skipif(sys.platform == "win32", reason="creating symbolic links requires elevated privileges on Windows")
def test_find_editor_symlinked_directory(tmp_path, monkeypatch) -> None:
    real_dir = tmp_path / "real_bin"
    real_dir.mkdir()
    make_exes(real_dir, ["nano"])
    link_dir = tmp_path / "link_bin"
    link_dir.symlink_to(real_dir, target_is_directory=True)

    # A PATH entry which is a symbolic link to a directory is searched
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.setenv("PATH", str(link_dir))
    assert cu.find_editor() == "nano"


def test_find_editor_prefers_earlier_editor(tmp_path, monkeypatch) -> None:
    # The editors are tried in order of preference, regardless of which PATH directory they are in
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    if sys.platform == "win32":
        make_exes(first_dir, ["notepad.exe"])
        make_exes(second_dir, ["edit.exe"])
        expected = "edit"
    else:
        make_exes(first_dir, ["nano"])
        make_exes(second_dir, ["emacs"])
        expected = "emacs"

    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join([str(first_dir), str(second_dir)]))
    assert cu.find_editor() == expected


def test_find_editor_path_not_set(tmp_path, monkeypatch) -> None:
    # Nothing is searched when there is no PATH, not even a default one
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.delenv("PATH", raising=False)
    assert cu.find_editor() is None


def test_find_editor_ignores_cwd(tmp_path, monkeypatch) -> None:
    # An editor in the current working directory isn't found unless that directory is in PATH
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    make_exes(tmp_path, ["edit.exe", "edit.bat", "edit", "notepad.exe"] if sys.platform == "win32" else ["vim", "nano"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.setenv("PATH", str(empty_dir))
    assert cu.find_editor() is None


def test_similarity() -> None:
    suggested_command = cu.suggest_similar("comand", ["command", "UNRELATED", "NOT_SIMILAR"])
    assert suggested_command == "command"
    suggested_command = cu.suggest_similar("command", ["COMMAND", "acommands"])
    assert suggested_command == "COMMAND"


def test_similarity_without_good_canididates() -> None:
    suggested_command = cu.suggest_similar("comand", ["UNRELATED", "NOT_SIMILAR"])
    assert suggested_command is None
    suggested_command = cu.suggest_similar("comand", [])
    assert suggested_command is None


def test_similarity_overwrite_function() -> None:
    options = ["history", "test"]
    suggested_command = cu.suggest_similar("test", options)
    assert suggested_command == "test"

    def custom_similarity_function(s1, s2) -> float:
        return 1.0 if "history" in (s1, s2) else 0.0

    suggested_command = cu.suggest_similar("test", options, similarity_function_to_use=custom_similarity_function)
    assert suggested_command == "history"

    suggested_command = cu.suggest_similar("history", options, similarity_function_to_use=custom_similarity_function)
    assert suggested_command == "history"

    suggested_command = cu.suggest_similar("test", ["test"], similarity_function_to_use=custom_similarity_function)
    assert suggested_command is None


def test_get_types_invalid_input() -> None:
    x = 1
    with pytest.raises(ValueError, match="Argument passed to get_types should be a function or method"):
        cu.get_types(x)


def test_get_types_empty() -> None:
    def a(b):
        print(b)

    param_ann, ret_ann = cu.get_types(a)
    assert ret_ann is None
    assert param_ann == {}


def test_get_types_non_empty() -> None:
    def foo(x: int) -> str:
        return f"{x * x}"

    param_ann, ret_ann = cu.get_types(foo)
    assert ret_ann is str
    param_name, param_value = next(iter(param_ann.items()))
    assert param_name == "x"
    assert param_value is int


def test_get_types_method() -> None:
    class Foo:
        def bar(self, x: bool) -> None:
            print(x)

    f = Foo()

    param_ann, ret_ann = cu.get_types(f.bar)
    assert ret_ann is None
    assert len(param_ann) == 1
    param_name, param_value = next(iter(param_ann.items()))
    assert param_name == "x"
    assert param_value is bool


def test_categorize() -> None:
    from cmd2 import constants

    category = "Test Category"
    attr_name = constants.COMMAND_ATTR_HELP_CATEGORY

    # Test single function
    def func1() -> None:
        pass

    cu.categorize(func1, category)
    assert getattr(func1, attr_name) == category

    # Test single method
    class Foo:
        def foo_method(self) -> None:
            pass

    f = Foo()
    cu.categorize(f.foo_method, category)
    assert getattr(Foo.foo_method, attr_name) == category

    # Test iterable
    def func2() -> None:
        pass

    class Bar:
        def bar_method(self) -> None:
            pass

    b = Bar()
    cu.categorize([func2, b.bar_method], category)
    assert getattr(func2, attr_name) == category
    assert getattr(Bar.bar_method, attr_name) == category


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
def test_proc_reader_producer_wait_times_out() -> None:
    import subprocess

    pipeline = mock.Mock()
    proc = mock.Mock(pid=321, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr, pipeline=pipeline)
    with mock.patch("os.waitpid", return_value=(0, 0)), pytest.raises(subprocess.TimeoutExpired):
        reader._wait_for_exit(0)
    pipeline._relay_producer_stop.assert_not_called()
    proc.wait.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.parametrize("foreground_group", [123, 456])
def test_proc_reader_relays_producer_stop(resolved, foreground_group) -> None:
    """A producer's stop suspends the job even while the consumer's watcher runs: the consumer may ignore Ctrl-Z.

    Unless a suspension that finished after the stop was reported, such as the one the
    consumer's own stop set off, has continued the pipeline already.
    """
    consumer = mock.Mock(pid=123, stdout=None, stderr=None, returncode=None)
    pipeline = cu.ProcReader(consumer, sys.stdout, sys.stderr)
    pipeline._terminal_fd = 10
    pipeline._original_group = 456
    # As while job control runs, cmd2's own handler takes the relay.
    pipeline._stop_handler = signal.getsignal(signal.SIGTSTP)
    proc = mock.Mock(pid=321, stdout=None, stderr=None, returncode=None)
    reader = cu.ProcReader(proc, sys.stdout, sys.stderr, pipeline=pipeline)
    stopped_status = (signal.SIGTSTP << 8) | 0x7F
    reports = iter([(proc.pid, stopped_status), (proc.pid, 0)])

    def waitpid(pid, options):
        report = next(reports)
        if resolved and report[1] == stopped_status:
            pipeline._suspensions += 1
        return report

    def resume(thread_id, signum):
        assert thread_id == threading.main_thread().ident
        assert signum == signal.SIGTSTP
        pipeline._job_resumed.set()

    with (
        leads_own_group(),
        mock.patch("os.waitpid", side_effect=waitpid),
        mock.patch("os.tcgetpgrp", return_value=foreground_group),
        mock.patch.object(pipeline, "_set_foreground_group") as foreground,
        mock.patch("os.killpg") as killpg,
        mock.patch("signal.pthread_kill", side_effect=resume) as relay,
    ):
        reader._wait_for_exit()
    assert proc.returncode == 0
    assert pipeline._suspensions == 1
    if resolved:
        relay.assert_not_called()
        killpg.assert_not_called()
        foreground.assert_not_called()
        return
    relay.assert_called_once()
    assert killpg.call_args_list == [mock.call(consumer.pid, signal.SIGSTOP), mock.call(consumer.pid, signal.SIGCONT)]
    if foreground_group == consumer.pid:
        foreground.assert_called_once_with(10, pipeline._original_group)
    else:
        foreground.assert_not_called()


@pytest.mark.parametrize("prefix", ["[ab]", "[!ab]"])
def test_get_exes_in_path_literal_brackets_in_name(tmp_path, monkeypatch, prefix: str) -> None:
    make_exes(tmp_path, ("[ab]-tool", "[!ab]-tool", "a-tool", "c-tool"))
    monkeypatch.setenv("PATH", str(tmp_path))

    assert cu.get_exes_in_path(prefix) == [f"{prefix}-tool"]


def test_get_exes_in_path_literal_brackets_in_directory(tmp_path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin[2026]"
    bin_dir.mkdir()
    make_exes(bin_dir, ("mytool", "other"))
    monkeypatch.setenv("PATH", str(bin_dir))

    assert sorted(cu.get_exes_in_path("")) == ["mytool", "other"]
    assert cu.get_exes_in_path("my") == ["mytool"]
    assert cu.get_exes_in_path("my*") == []
    assert cu.get_exes_in_path("my?") == []


@pytest.mark.skipif(sys.platform == "win32", reason="'*' and '?' are not legal in Windows file names")
@pytest.mark.parametrize("prefix", ["my*", "my?"])
def test_get_exes_in_path_literal_wildcards_in_name(tmp_path, monkeypatch, prefix: str) -> None:
    make_exes(tmp_path, ("my*tool", "my?tool", "mytool", "myxtool"))
    monkeypatch.setenv("PATH", str(tmp_path))

    # A wildcard is matched as a literal character instead of being expanded
    assert cu.get_exes_in_path(prefix) == [f"{prefix}tool"]


@pytest.mark.skipif(sys.platform == "win32", reason="'*' and '?' are not legal in Windows file names")
@pytest.mark.parametrize("dir_name", ["bin*", "bin?"])
def test_get_exes_in_path_literal_wildcards_in_directory(tmp_path, monkeypatch, dir_name: str) -> None:
    # The wildcard in the PATH directory would also match this directory if it were expanded
    for cur_dir, exe_name in ((dir_name, "mytool"), ("bin2", "decoy")):
        bin_dir = tmp_path / cur_dir
        bin_dir.mkdir()
        make_exes(bin_dir, [exe_name])
    monkeypatch.setenv("PATH", str(tmp_path / dir_name))

    assert cu.get_exes_in_path("") == ["mytool"]
    assert cu.get_exes_in_path("my") == ["mytool"]
    assert cu.get_exes_in_path("de") == []


@pytest.mark.skipif(sys.platform == "win32", reason="creating symbolic links requires elevated privileges on Windows")
def test_get_exes_in_path_symlinked_directory(tmp_path, monkeypatch) -> None:
    real_dir = tmp_path / "real_bin"
    real_dir.mkdir()
    make_exes(real_dir, ["mytool"])
    link_dir = tmp_path / "link_bin"
    link_dir.symlink_to(real_dir, target_is_directory=True)

    # A PATH entry which is a symbolic link to a directory is searched
    monkeypatch.setenv("PATH", str(link_dir))
    assert cu.get_exes_in_path("my") == ["mytool"]

    # An executable reachable through more than one PATH entry is only returned once
    monkeypatch.setenv("PATH", os.pathsep.join([str(real_dir), str(link_dir), str(real_dir)]))
    assert cu.get_exes_in_path("my") == ["mytool"]


def test_get_path_dirs_does_not_resolve_entries(monkeypatch) -> None:
    # Resolving an entry can raise an exception, such as for one on a network share which can't be reached
    # on Windows. Since find_editor() runs when cmd2 is imported, that would keep cmd2 from being imported.
    monkeypatch.setenv("PATH", os.pathsep.join(["/unreachable/bin", "relative_bin", "/unreachable/bin"]))
    with mock.patch("os.path.realpath", side_effect=OSError("network path was not found")):
        assert cu._get_path_dirs() == {"/unreachable/bin", "relative_bin"}
        assert cu.get_exes_in_path("my") == []
        monkeypatch.delenv("EDITOR", raising=False)
        assert cu.find_editor() is None

    monkeypatch.delenv("PATH")
    assert cu._get_path_dirs() == set()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not allow the current working directory to be removed")
@pytest.mark.parametrize("unusable_entry", ["", "relative_bin"])
def test_get_exes_in_path_removed_cwd(tmp_path, monkeypatch, unusable_entry: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make_exes(bin_dir, ["mytool"])
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    cwd.rmdir()

    # An empty or relative PATH entry can't be searched, but that doesn't stop the others from being searched
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), unusable_entry]))
    assert cu.get_exes_in_path("my") == ["mytool"]


@pytest.mark.parametrize(
    ("platform", "matches", "expected"),
    [
        # Nothing special
        ("linux", ["file.txt", "dir/other-file_2.txt", "~/caf\u00e9.txt", "a]b", "a=b", "c#.txt"], ""),
        ("win32", ["file.txt", "C:\\dir\\other-file_2.txt", "~\\file.txt", "c#.txt", "cost$5.txt"], ""),
        # One special match is enough
        ("linux", ["file.txt", "my file.txt"], '"'),
        ("win32", ["file.txt", "my file.txt"], '"'),
        # Glob patterns
        ("linux", ["my*file.txt"], '"'),
        ("linux", ["my?file.txt"], '"'),
        ("linux", ["notes[2026].txt"], '"'),
        # A '[' is a bad pattern to some shells even without a ']'
        ("linux", ["g["], '"'),
        # These are only special at the start
        ("linux", ["#autosave#"], '"'),
        ("linux", ["=equals"], '"'),
        # Shell syntax
        ("linux", ["a&b"], '"'),
        ("linux", ["a;b"], '"'),
        ("linux", ["a|b"], '"'),
        ("linux", ["a<b"], '"'),
        ("linux", ["a>b"], '"'),
        ("linux", ["a(b)"], '"'),
        ("linux", ["{a,b}"], '"'),
        # Quote with whichever quote character the matches don't contain
        ("linux", ["it's"], '"'),
        ("linux", ['say"hi"'], "'"),
        # Single quotes are needed for what a shell expands within double quotes
        ("linux", ["cost$5"], "'"),
        ("linux", ["back`tick"], "'"),
        ("linux", ["back\\slash"], "'"),
        ("linux", ["cost$5", "it's"], '"'),
        # cmd.exe only understands double quotes, and it has different special characters
        ("win32", ["a&b.txt"], '"'),
        ("win32", ["a^b.txt"], '"'),
        ("win32", ["file(1).txt"], '"'),
        ("win32", ["notes[2026].txt"], '"'),
        ("win32", ["{guid}"], '"'),
        ("win32", ["a,b.txt"], '"'),
        ("win32", ["a=b.txt"], '"'),
        ("win32", ["a;b.txt"], '"'),
        ("win32", ["a+b.txt"], '"'),
        ("win32", ["wow!.txt"], '"'),
        ("win32", ["back`tick.txt"], '"'),
        ("win32", ["it's.txt"], '"'),
    ],
)
def test_shell_quote_char(monkeypatch, platform: str, matches: list[str], expected: str) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert cu._shell_quote_char(matches) == expected
