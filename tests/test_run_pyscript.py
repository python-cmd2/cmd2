"""Unit/functional testing for run_pytest in cmd2"""

import os
import pathlib
import sys
import threading
from unittest import (
    mock,
)

import pytest

from cmd2 import rich_utils as ru
from cmd2.string_utils import quote

from .conftest import (
    odd_file_names,
    run_cmd,
    with_ansi_style,
)


def test_run_pyscript(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "script.py")
    expected = "This is a python script running ..."

    out, _err = run_cmd(base_app, f"run_pyscript {python_script}")
    assert expected in out
    assert base_app.last_result is True


def test_run_pyscript_recursive_not_allowed(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "recursive.py")
    expected = "Recursively entering interactive Python shells is not allowed"

    _out, err = run_cmd(base_app, f"run_pyscript {python_script}")
    assert err[0] == expected
    assert base_app.last_result is False


def test_run_pyscript_with_nonexist_file(base_app) -> None:
    python_script = "does_not_exist.py"
    _out, err = run_cmd(base_app, f"run_pyscript {python_script}")
    assert "Error reading script file" in err[0]
    assert base_app.last_result is False


def test_run_pyscript_with_non_python_file(base_app, request, monkeypatch) -> None:
    # Mock out the read_input call so we don't actually wait for a user's response on stdin
    read_input_mock = mock.MagicMock(name="read_input", return_value="2")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    test_dir = os.path.dirname(request.module.__file__)
    filename = os.path.join(test_dir, "scripts", "help.txt")
    _out, err = run_cmd(base_app, f"run_pyscript {filename}")
    assert "does not have a .py extension" in err[0]
    assert base_app.last_result is False


@pytest.mark.parametrize("python_script", odd_file_names)
def test_run_pyscript_with_odd_file_names(base_app, python_script, monkeypatch) -> None:
    """Pass in file names with various patterns. Since these files don't exist, we will rely
    on the error text to make sure the file names were processed correctly.
    """
    # Mock read_input to get us passed the warning about not ending in .py
    read_input_mock = mock.MagicMock(name="read_input", return_value="1")
    monkeypatch.setattr("cmd2.Cmd.read_input", read_input_mock)

    _out, err = run_cmd(base_app, f"run_pyscript {quote(python_script)}")
    err = "".join(err)
    assert f"Error reading script file '{python_script}'" in err
    assert base_app.last_result is False


def test_run_pyscript_with_exception(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "raises_exception.py")
    _out, err = run_cmd(base_app, f"run_pyscript {python_script}")
    assert err[0].startswith("Traceback")
    assert "TypeError: unsupported operand type(s) for +: 'int' and 'str'" in err[-1]
    assert base_app.last_result is True


def test_run_pyscript_requires_an_argument(base_app) -> None:
    _out, err = run_cmd(base_app, "run_pyscript")
    assert "the following arguments are required: script_path" in err[1]
    assert base_app.last_result is None


def test_run_pyscript_help(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "help.py")
    out1, _err1 = run_cmd(base_app, "help")
    out2, _err2 = run_cmd(base_app, f"run_pyscript {python_script}")
    assert out1
    assert out1 == out2


def test_scripts_add_to_history(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "help.py")
    command = f"run_pyscript {python_script}"

    # Add to history
    base_app.scripts_add_to_history = True
    base_app.history.clear()
    run_cmd(base_app, command)
    assert len(base_app.history) == 2
    assert base_app.history.get(1).raw == command
    assert base_app.history.get(2).raw == "help"

    # Do not add to history
    base_app.scripts_add_to_history = False
    base_app.history.clear()
    run_cmd(base_app, command)
    assert len(base_app.history) == 1
    assert base_app.history.get(1).raw == command


def test_run_pyscript_dir(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "pyscript_dir.py")

    out, _err = run_cmd(base_app, f"run_pyscript {python_script}")
    assert out[0] == "['cmd_echo']"


def test_py_bridge_capture_isolation() -> None:
    """Verify that PyBridge captures poutput but not raw print from within a command."""
    import cmd2
    from cmd2.py_bridge import PyBridge

    class App(cmd2.Cmd):
        def do_test_capture(self, _):
            print("process_stdout")
            self.poutput("app_stdout")

    app = App()
    bridge = PyBridge(app)
    result = bridge("test_capture")

    # Verify isolation: only the application stream should be in the result
    assert result.stdout == "app_stdout\n"
    assert "process_stdout" not in result.stdout


def test_run_pyscript_stop(base_app, request) -> None:
    # Verify onecmd_plus_hooks() returns True if any commands in a pyscript return True for stop
    test_dir = os.path.dirname(request.module.__file__)

    # help.py doesn't run any commands that return True for stop
    python_script = os.path.join(test_dir, "pyscript", "help.py")
    stop = base_app.onecmd_plus_hooks(f"run_pyscript {python_script}")
    assert not stop

    # stop.py runs the quit command which does return True for stop
    python_script = os.path.join(test_dir, "pyscript", "stop.py")
    stop = base_app.onecmd_plus_hooks(f"run_pyscript {python_script}")
    assert stop


def test_run_pyscript_environment(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "environment.py")
    out, _err = run_cmd(base_app, f"run_pyscript {python_script}")

    assert out[0] == "PASSED"


def test_run_pyscript_self_in_py(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "self_in_py.py")

    # Set self_in_py to True and make sure we see self
    base_app.self_in_py = True
    out, _err = run_cmd(base_app, f"run_pyscript {python_script}")
    assert "I see self" in out[0]

    # Set self_in_py to False and make sure we can't see self
    base_app.self_in_py = False
    out, _err = run_cmd(base_app, f"run_pyscript {python_script}")
    assert "I do not see self" in out[0]


def test_run_pyscript_py_locals(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "py_locals.py")

    # Make sure pyscripts can't edit Cmd.py_locals. It used to be that cmd2 was passing its py_locals
    # dictionary to the py environment instead of a shallow copy.
    base_app.py_locals["test_var"] = 5

    # Place an editable object in py_locals. Since we make a shallow copy of py_locals,
    # this object should be editable from the py environment.
    base_app.py_locals["my_list"] = []

    run_cmd(base_app, f"run_pyscript {python_script}")

    # test_var should still exist
    assert base_app.py_locals["test_var"] == 5

    # my_list should be edited
    assert base_app.py_locals["my_list"][0] == 2


def test_run_pyscript_app_echo(base_app, request) -> None:
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "echo.py")
    out, _err = run_cmd(base_app, f"run_pyscript {python_script}")

    # Only the edit help text should have been echoed to pytest's stdout
    assert out[0] == "Usage: edit [-h] [file_path]"


@with_ansi_style(ru.AllowStyle.ALWAYS)
def test_run_pyscript_print(base_app, request, capsys) -> None:
    """Verify that py_print() (the print() replacement in pyscripts) works correctly."""
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "test_print.py")
    out, err = run_cmd(base_app, f"run_pyscript {python_script}")

    # Verify contents of self.stdout
    assert len(out) == 4
    assert out[0] == "hello-world"
    assert out[1] == "no newline here"
    assert out[2] == "1:2:3."
    assert out[3] == "\x1b[34mI am Rich Text\x1b[0m"

    # Verify contents of sys.stderr
    assert len(err) == 1
    assert err[0] == "this goes to sys.stderr"

    # Verify contents of sys.stdout
    stdout, _ = capsys.readouterr()
    assert "this goes to sys.stdout" in stdout


def test_run_pyscript_print_redirection(base_app, request, tmp_path, capsys) -> None:
    """Verify that py_print() (the print() replacement in pyscripts) respects cmd2 redirection."""
    test_dir = os.path.dirname(request.module.__file__)
    python_script = os.path.join(test_dir, "pyscript", "test_print.py")
    out_file = tmp_path / "out.txt"

    # Run the pyscript with redirection
    base_app.onecmd_plus_hooks(f"run_pyscript {python_script} > {out_file}")
    out, err = capsys.readouterr()

    # Verify the output file contains what we expect from print()
    content = pathlib.Path(out_file).read_text(encoding="utf-8")

    # Look for everything written to self.stdout
    assert len(content.splitlines()) == 4
    assert "hello-world\n" in content
    assert "no newline here\n" in content
    assert "1:2:3.\n" in content
    assert "I am Rich Text\n" in content

    # Nothing else should have been redirected
    assert "this goes to sys.stdout" not in content
    assert "this goes to sys.stderr" not in content

    # Verify the remaining output when to the correct stream
    assert "this goes to sys.stdout" in out
    assert "this goes to sys.stderr" in err


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_run_pyscript_reads_utf8(base_app, non_utf8_locale, tmp_path, encoding) -> None:
    python_script = tmp_path / "script.py"
    python_script.write_text('print("Łukasz ✨")\n', encoding=encoding)

    out, err = run_cmd(base_app, f'run_pyscript "{python_script}"')

    assert err == []
    assert out == ["Łukasz ✨"]
    assert base_app.last_result is True


def test_run_pyscript_honors_coding_declaration(base_app, non_utf8_locale, tmp_path) -> None:
    # Ł is the byte 0xA3 in ISO 8859-2. That byte is "£" in cp1252 and is not valid UTF-8,
    # so only the encoding named on the coding line gives the right text.
    python_script = tmp_path / "script.py"
    python_script.write_text('# -*- coding: iso-8859-2 -*-\nprint("Łukasz")\n', encoding="iso-8859-2")

    out, err = run_cmd(base_app, f'run_pyscript "{python_script}"')

    assert err == []
    assert out == ["Łukasz"]
    assert base_app.last_result is True


@pytest.mark.parametrize(
    "script",
    [
        # Python looks for the encoding in the first two lines, so a bad byte fails there ...
        pytest.param(b'print("caf\xe9")\n', id="invalid-utf8-in-first-two-lines"),
        # ... and a later one fails when the rest of the file is read
        pytest.param(b'x = 1\ny = 2\nprint("caf\xe9")\n', id="invalid-utf8-after-first-two-lines"),
        pytest.param(b'# -*- coding: no-such-codec -*-\nprint("x")\n', id="unknown-encoding-on-coding-line"),
        # hex is a codec, but it converts bytes to bytes instead of decoding text
        pytest.param(b'# -*- coding: hex -*-\nprint("x")\n', id="codec-that-is-not-a-text-encoding"),
        # undefined is a real encoding whose only purpose is to fail
        pytest.param(b'# -*- coding: undefined -*-\nprint("x")\n', id="encoding-that-always-fails"),
    ],
)
def test_run_pyscript_with_undecodable_file(base_app, tmp_path, script) -> None:
    python_script = tmp_path / "script.py"
    python_script.write_bytes(script)

    out, err = run_cmd(base_app, f'run_pyscript "{python_script}"')

    assert out == []
    assert "Error reading script file" in err[0]
    assert base_app.last_result is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX named pipes")
def test_run_pyscript_reads_named_pipe(base_app, tmp_path) -> None:
    # A named pipe can be read only once, from start to end. It cannot be rewound.
    python_script = tmp_path / "script.py"
    os.mkfifo(python_script)
    # Opening a named pipe waits for the other end, so the script is written from another thread.
    # The thread is a daemon and the join has a timeout so that a failure cannot hang the tests.
    writer = threading.Thread(
        target=python_script.write_text, args=('print("from a pipe")\n',), kwargs={"encoding": "utf-8"}, daemon=True
    )
    writer.start()

    out, err = run_cmd(base_app, f'run_pyscript "{python_script}"')
    writer.join(timeout=5)

    assert err == []
    assert out == ["from a pipe"]
    assert base_app.last_result is True
