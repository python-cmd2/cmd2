"""What the user is told, once, when something is wrong with the reserved toolbar."""

import contextlib
import sys
import threading

import pytest
from prompt_toolkit.renderer import CPR_Support, Renderer

from cmd2.toolbar.reserved_toolbar import ReservedToolbar
from cmd2.toolbar.toolbar_painter import ToolbarPainter

from .test_integration_terminal import PAGER_BODY, wait_for
from .test_reserved_lines import COUNTS, Rows

NOT_UPDATED = "Bottom toolbar was not updated after an error: ValueError('no weather')"
LOST_ROWS = "Bottom toolbar lost its reserved rows after an error: OSError('no terminal')"
NO_REPORTS = "the terminal does not report its cursor"


class Weather:
    """The text of a toolbar, which can be asked to fail."""

    def __init__(self, rows: Rows) -> None:
        self.rows = rows
        self.fails = False
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        if self.fails:
            raise ValueError("no weather")
        return self.rows.content


@pytest.fixture
def make_rows(monkeypatch):
    """Make applications which are closed when the test is over, whose standard error is their terminal."""
    made: list[Rows] = []

    def make(*args, **kwargs) -> Rows:
        rows = Rows(*args, **kwargs)
        made.append(rows)
        rows.weather = rows.app.main_session.bottom_toolbar = Weather(rows)
        monkeypatch.setattr(sys, "stderr", rows.terminal)
        return rows

    yield make
    for rows in made:
        rows.harness.close()


@contextlib.contextmanager
def bounded(give_up):
    """Have a wait which nothing ends fail the test, not hang it."""
    watchdog = threading.Timer(4, give_up)
    watchdog.daemon = True
    watchdog.start()
    try:
        yield
    finally:
        watchdog.cancel()
        watchdog.join()


def refresh(rows: Rows, times: int = 1) -> None:
    """Have the toolbar drawn during a command, as its refresh interval does."""
    display = rows.app._command_toolbar
    for _ in range(times):
        display._call_in_ui(rows.app.reserved_toolbar.refresh)
    # What was put off until the refresh was over has been done by now
    display._call_in_ui(lambda: None)


def told(rows: Rows) -> list[str]:
    """The messages on the terminal, and those which wait for the next main prompt."""
    shown = [row for row in rows.scrolled_off + rows.shown if "after an error" in row]
    return shown + [str(alert.msg) for alert in rows.app._alert_queue]


@pytest.mark.parametrize("lines", COUNTS)
class TestCallback:
    def test_it_fails_during_a_command(self, make_rows, lines) -> None:
        """The rows keep what they last showed, and show the callback's text again once it works."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("one\n")
            rows.weather.fails = True
            refresh(rows, 5)
            assert told(rows) == [NOT_UPDATED]
            assert rows.is_reserved(24)

            rows.weather.fails = False
            rows.content = "NEW"
            refresh(rows)
            assert rows.band == ["NEW", "", ""][:lines]
            rows.write("two\n")
            assert [row for row in rows.shown[:-lines] if row] == ["one", NOT_UPDATED, "two"]

    def test_it_fails_at_the_prompt(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            rows.weather.fails = True
            before = rows.weather.calls
            for _ in range(3):
                assert rows.read_prompt() == "next"
            assert rows.weather.calls > before + 1
            assert told(rows) == [NOT_UPDATED]
            assert rows.is_reserved(24)

    def test_it_fails_from_the_start(self, make_rows, lines) -> None:
        """An application whose toolbar does not work still starts."""
        rows = make_rows(lines)
        rows.weather.fails = True
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            assert told(rows) == [NOT_UPDATED]
            rows.weather.fails = False
            assert rows.read_prompt() == "next"
            assert rows.is_reserved(24)

    def test_it_fails_as_the_pager_opens(self, make_rows, lines) -> None:
        """The pager draws the toolbar with its own page. Without the one there is not the other.

        The text is then shown some other way, by the caller of page(), and nothing waits for a
        pager which is not to be seen.
        """
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.weather.fails = True
            display = rows.app._command_toolbar
            with bounded(display.pager_close_requested.set):
                assert display.page(PAGER_BODY, chop=False) is False
            stopped = "Bottom toolbar stopped after an error: ValueError('no weather')"
            assert wait_for(lambda: stopped in told(rows))
            assert not any(row.startswith("row 0") for row in rows.scrolled_off + rows.shown)


class TestPromptFails:
    """It is the application's to be told of, as it is with legacy rendering, and is not for the toolbar to hide."""

    @pytest.mark.parametrize("anchor_known", [True, False])
    def test_from_the_start(self, make_rows, anchor_known) -> None:
        """The caller is told. prompt-toolkit would ask for Enter, and fail again at the next frame, without end."""
        rows = make_rows(1)
        handled = []
        rows.app.main_session.app._handle_exception = lambda _loop, context: handled.append(context)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            if not anchor_known:
                # Nothing can be drawn until the terminal says where, by when the prompt is well under way
                rows.app.reserved_toolbar.bridge.forget_prompt_anchor()
                rows.app.reserved_toolbar.bridge.require_resynchronization("another program had the terminal")
            rows.app.main_session.message = lambda: 1 / 0
            with bounded(rows.harness.pipe.close), pytest.raises(ZeroDivisionError):
                rows.app.main_session.prompt()
            assert not handled
            rows.app.main_session.message = "TEST> "
            assert rows.read_prompt() == "next"

    def test_once_it_is_on_the_screen(self, make_rows) -> None:
        """prompt-toolkit shows the error above the prompt, which is drawn again after it."""
        rows = make_rows(1)
        ui = rows.app.main_session.app
        handled = []
        failures = [ValueError("no prompt")]

        def prompt() -> str:
            if ui.current_buffer.text == "next" and failures:
                raise failures.pop()
            return "TEST> "

        def handle(_loop, context) -> None:
            handled.append(str(context["exception"]))
            ui.invalidate()

        ui._handle_exception = handle
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            rows.app.main_session.message = prompt
            rows.harness.pipe.send_text("next")
            ui.after_render += lambda _app: handled and rows.harness.pipe.send_text("\n")
            with bounded(rows.harness.pipe.close):
                assert rows.app.main_session.prompt() == "next"
            assert handled == ["no prompt"]
            assert "TEST> next" in rows.shown


def test_a_terminal_which_never_reports_its_cursor(make_rows, monkeypatch) -> None:
    """prompt-toolkit says so above the prompt, which has to be drawn again after that without knowing where it is.

    The rows are given up for it. prompt-toolkit shows no toolbar of its own on such a terminal.
    """
    monkeypatch.setattr(Renderer, "CPR_TIMEOUT", 0.02)
    rows = make_rows(2)
    rows.terminal.screen.write_process_input = lambda _reply: None
    answered = []

    def answer(app) -> None:
        if not answered and app.renderer.cpr_support is CPR_Support.NOT_SUPPORTED and "TEST>" in rows.shown:
            answered.append(True)
            rows.harness.pipe.send_text("next\n")

    rows.app.main_session.app.after_render += answer
    with rows.app._reserved_toolbar_context():
        for _ in range(2):
            answered.clear()
            with bounded(rows.harness.pipe.close):
                assert rows.app._read_raw_input("TEST> ", rows.app.main_session) == "next"
        assert not rows.app.reserved_toolbar.is_active
        assert rows.terminal.screen.margins is None
    assert [row for row in rows.shown if row.startswith(("TEST>", "BAR"))] == ["TEST> next"] * 2
    assert len(told(rows)) == 1
    assert NO_REPORTS in told(rows)[0]


@pytest.fixture
def broken_paint(monkeypatch):
    """Have a number of paints of the toolbar fail as they do when the terminal does not take them."""
    left = [0]
    paint = ToolbarPainter.paint

    def failing(self, prepared) -> bool:
        if left[0]:
            left[0] -= 1
            raise OSError("no terminal")
        return paint(self, prepared)

    monkeypatch.setattr(ToolbarPainter, "paint", failing)
    return left


class TestFallback:
    def test_during_a_command(self, make_rows, broken_paint) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("one\n")
            broken_paint[0] = 2
            refresh(rows, 2)
            assert rows.app.reserved_toolbar.bridge is None
            assert wait_for(lambda: told(rows) == [LOST_ROWS])
            rows.write("two\n")
            # The toolbar is drawn with the output from now on, below all of it. That can scroll the first
            # line off, if where the cursor was before it is only heard of now.
            expected = ["one", LOST_ROWS, "two", "BAR 1"]
            assert wait_for(lambda: [row for row in rows.scrolled_off + rows.shown if row] == expected)
        assert not rows.app._alert_queue

    def test_at_the_prompt(self, make_rows, broken_paint) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context():
            assert rows.read_prompt() == "next"
            broken_paint[0] = 2
            # Anything which changes what the toolbar shows has it painted again
            contents = iter(range(1000))
            rows.app.main_session.bottom_toolbar = lambda: f"BAR {next(contents)}"
            for _ in range(3):
                assert rows.read_prompt() == "next"
            assert rows.app.reserved_toolbar.bridge is None
            assert told(rows) == [LOST_ROWS]

    @staticmethod
    def fail_at_the_next_renewal(rows: Rows) -> None:
        """Have the terminal not take the rows back, just after it did not take what the toolbar shows."""
        reserved = rows.app.reserved_toolbar

        def fail() -> None:
            reserved._consecutive_paint_failures = 1
            raise OSError("no terminal")

        reserved.display.renew_region = fail

    @pytest.mark.parametrize("ask", ["prompt", "input", "select"])
    def test_as_a_prompt_begins(self, make_rows, monkeypatch, ask) -> None:
        """It is asked with legacy rendering, and answered."""
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            bridge = rows.app.reserved_toolbar.bridge
            finish = bridge.finish_command_output

            def finish_then_fail() -> None:
                finish()
                self.fail_at_the_next_renewal(rows)

            monkeypatch.setattr(bridge, "finish_command_output", finish_then_fail)
            rows.harness.pipe.send_text("1\r")
            with bounded(rows.harness.pipe.close):
                if ask == "prompt":
                    answer = rows.app._read_raw_input("TEST> ", rows.app.main_session)
                else:
                    answer = rows.app.read_input("TEST> ") if ask == "input" else rows.app.select(["1", "2"])
            assert answer == "1"
            assert not rows.app.reserved_toolbar.is_active
        assert told(rows) == [LOST_ROWS]

    def test_a_failure_which_does_not_last_is_not_worth_a_message(self, make_rows, broken_paint) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.content = "NEW"
            broken_paint[0] = 1
            refresh(rows, 3)
            assert rows.band == ["NEW"]
            assert rows.app.reserved_toolbar.is_active
        assert told(rows) == []

    def test_when_the_bridge_gives_up_inside_a_transaction(self, make_rows) -> None:
        """Writing the message there would take the lock of the streams with the terminal's held."""
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            reserved = rows.app.reserved_toolbar

            def give_up() -> None:
                with reserved.lock.transaction("commit"):
                    reserved.bridge.stop_reserved_emission(OSError("no terminal"))
                    assert told(rows) == []

            rows.app._command_toolbar._call_in_ui(give_up)
            assert wait_for(lambda: told(rows) == [LOST_ROWS])

    @pytest.mark.parametrize("guest_fails", [True, False])
    def test_after_another_program(self, make_rows, monkeypatch, guest_fails) -> None:
        """The command is told by the exception, unless the program has one of its own to tell it of."""
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            display = rows.app.reserved_toolbar.display

            def fail() -> None:
                raise OSError("no terminal")

            def run() -> None:
                with rows.app.suspend_bottom_toolbar():
                    monkeypatch.setattr(display, "reacquire_region_after_handoff", fail)
                    if guest_fails:
                        raise RuntimeError("no program")

            with pytest.raises(RuntimeError if guest_fails else OSError, match="no program" if guest_fails else "no terminal"):
                run()
            assert told(rows) == ([LOST_ROWS] if guest_fails else [])

    def test_a_message_which_cannot_be_written_harms_nothing(self, make_rows, monkeypatch, broken_paint) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            monkeypatch.setattr(rows.app, "perror", lambda *_args, **_kwargs: 1 / 0)
            broken_paint[0] = 2
            refresh(rows, 2)
            rows.write("still here\n")
            assert wait_for(lambda: "still here" in rows.shown)
            assert not rows.app._command_toolbar.failed


def test_nothing_is_said_without_an_application_to_say_it(make_rows, broken_paint) -> None:
    """Nobody need listen, as when the class is used on its own."""
    rows = make_rows(1)
    toolbar = ReservedToolbar(rows.app.main_session, lambda: rows.app.main_session.bottom_toolbar)
    with toolbar:
        broken_paint[0] = 2
        for content in ("ONE", "TWO"):
            rows.content = content
            toolbar.refresh()
        assert toolbar.bridge is None
