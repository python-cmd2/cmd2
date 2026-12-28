"""What other threads write while the pager has the screen, which is shown once it is closed."""

import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from .test_integration_terminal import pages, run_pager, wait_for
from .test_reserved_lines import COUNTS, Rows

BODY = "\n".join(f"row {index:03d}" for index in range(200))


@pytest.fixture
def make_rows(monkeypatch):
    """Make applications which are closed when the test is over, on terminals with an alternate screen."""
    made: list[Rows] = []

    def make(*args, **kwargs) -> Rows:
        rows = Rows(*args, **kwargs)
        made.append(rows)
        rows.terminal.screen.models_alternate_screen = True
        # The command toolbar takes over each of the standard streams which is a terminal
        monkeypatch.setattr(sys, "stderr", rows.terminal)
        monkeypatch.setenv("TERM", "xterm")
        monkeypatch.setattr(rows.app, "stdin", rows.terminal)
        return rows

    yield make
    for rows in made:
        rows.harness.close()


def on_another_thread(write) -> None:
    """Write from a thread of its own, which must not have to wait for the pager."""
    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(timeout=5)
    assert not writer.is_alive()


def everything(rows: Rows) -> list[str]:
    """What the terminal shows and has scrolled off, without the reserved rows."""
    return [row for row in rows.scrolled_off + rows.shown[: -rows.lines] if row]


@pytest.mark.parametrize("lines", COUNTS)
class TestHeldOutput:
    def test_it_is_shown_in_order_once_the_pager_is_closed(self, make_rows, lines) -> None:
        rows = make_rows(lines)

        def write() -> None:
            rows.app.poutput("one")
            rows.app.perror("two", style=None)
            rows.app.stdout.buffer.write(b"three\n")
            assert rows.app.stdout.write("four\n") == 5
            rows.app.stdout.flush()

        def talk() -> None:
            # The toolbar is the last of the page to be drawn, and this began with the first
            assert wait_for(lambda: rows.band == rows.names)
            page = rows.shown
            on_another_thread(write)
            # Nothing of it reaches the terminal, let alone the page
            assert "one" not in rows.terminal.getvalue()
            assert rows.shown == page

        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            rows.write("before\n")
            assert run_pager(rows.harness, rows.terminal, while_open=talk)
            rows.write("after\n")
            assert everything(rows) == ["before", "one", "two", "three", "four", "after"]
            assert wait_for(lambda: rows.is_reserved(24))

    def test_it_is_held_from_before_the_pager_takes_the_screen(self, make_rows, monkeypatch, lines) -> None:
        """The pager begins by erasing the row the cursor is on, with whatever has been written there."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            renderer = rows.app.main_session.app.renderer
            erase = renderer.erase

            def write_then_erase(**kwargs) -> None:
                monkeypatch.setattr(renderer, "erase", erase)
                on_another_thread(lambda: rows.app.poutput("held", end=""))
                erase(**kwargs)

            rows.write("before")
            monkeypatch.setattr(renderer, "erase", write_then_erase)
            assert run_pager(rows.harness, rows.terminal)
            rows.write(" and after\n")
            assert everything(rows) == ["before", "held and after"]

    def test_more_than_a_screen_of_it_scrolls_above_the_toolbar(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        held = [f"held {number}" for number in range(60)]

        def talk() -> None:
            on_another_thread(lambda: [rows.app.poutput(line) for line in held])

        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            assert run_pager(rows.harness, rows.terminal, while_open=talk)
            rows.write("after\n")
            assert everything(rows) == [*held, "after"]
            assert wait_for(lambda: rows.is_reserved(24))

    def test_a_line_it_leaves_unfinished_is_kept_above_the_next_prompt(self, make_rows, lines) -> None:
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            with rows.app._command_toolbar_context():
                assert run_pager(
                    rows.harness,
                    rows.terminal,
                    while_open=lambda: on_another_thread(lambda: rows.app.poutput("half", end="")),
                )
            assert rows.read_prompt() == "next"
            assert everything(rows) == ["half", "TEST> next"]


def pages_opened(rows: Rows, executor: ThreadPoolExecutor, *titles: str) -> list:
    """Open a pager in a thread of its own for each title, the last of them on top."""
    pagers = []
    for title in titles:
        pagers.append(executor.submit(rows.app.ppaged, f"{title}\n{BODY}"))
        assert wait_for(lambda title=title: pages(rows.harness, title))
    return pagers


def test_it_waits_for_the_last_of_several_pagers(make_rows) -> None:
    rows = make_rows(1)
    with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context(), ThreadPoolExecutor() as executor:
        pagers = pages_opened(rows, executor, "first", "second")
        try:
            rows.app.poutput("under both")
            rows.harness.pipe.send_text("q")
            pagers[1].result(timeout=5)
            assert wait_for(lambda: pages(rows.harness, "first"))
            rows.app.poutput("under one")
            assert "under" not in rows.terminal.getvalue()
            rows.harness.pipe.send_text("q")
            pagers[0].result(timeout=5)
        finally:
            if not all(pager.done() for pager in pagers):
                rows.app._command_toolbar.pager_close_requested.set()
        assert everything(rows) == ["under both", "under one"]


def test_it_comes_before_a_program_which_is_given_the_terminal(make_rows) -> None:
    """Suspending the toolbar closes the pagers. What was held must not come out after the program's own output."""
    rows = make_rows(1)
    with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context(), ThreadPoolExecutor() as executor:
        pagers = pages_opened(rows, executor, "first")
        try:
            rows.app.poutput("held")
            with rows.app.suspend_bottom_toolbar():
                assert everything(rows) == ["held"]
        finally:
            rows.app._command_toolbar.pager_close_requested.set()
            pagers[0].result(timeout=5)


class TestThePagerFails:
    """However the pager comes to its end, what was held is shown, and nothing more is held."""

    @staticmethod
    def check(rows: Rows) -> None:
        rows.app.poutput("after")
        assert wait_for(lambda: "after" in everything(rows))
        assert everything(rows).count("held") == 1
        assert everything(rows).index("held") < everything(rows).index("after")

    def test_as_it_opens(self, make_rows, monkeypatch) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            renderer = rows.app.main_session.app.renderer

            def fail(**kwargs) -> None:
                # The screen which the pager was to be opened from is erased first, and again as it is given up
                if not kwargs["leave_alternate_screen"]:
                    on_another_thread(lambda: rows.app.poutput("held"))
                raise OSError("no pager")

            with monkeypatch.context() as patched:
                patched.setattr(renderer, "erase", fail)
                with pytest.raises(OSError, match="no pager"):
                    rows.app._command_toolbar.page(BODY, chop=False)
            self.check(rows)

    def test_and_the_rows_are_given_up_with_it(self, make_rows) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            reserved = rows.app.reserved_toolbar

            def talk() -> None:
                on_another_thread(lambda: rows.app.poutput("held"))
                rows.app._command_toolbar._call_in_ui(reserved.stop)
                assert "held" not in rows.terminal.getvalue()

            assert run_pager(rows.harness, rows.terminal, while_open=talk)
            assert reserved.bridge is None
            self.check(rows)

    def test_as_the_display_does(self, make_rows) -> None:
        rows = make_rows(1)
        with rows.app._reserved_toolbar_context(), rows.app._command_toolbar_context():
            display = rows.app._command_toolbar

            def talk() -> None:
                on_another_thread(lambda: rows.app.poutput("held"))
                loop = display.app.loop
                loop.call_soon_threadsafe(display._loop_error, loop, {"exception": ValueError("broken")})

            with ThreadPoolExecutor() as executor:

                def drive() -> None:
                    assert wait_for(lambda: rows.shown[0] == "row 000")
                    talk()

                driver = executor.submit(drive)
                assert display.page(BODY, chop=False) is False
                driver.result(timeout=5)
            self.check(rows)
            # It was written before the display stopped, and is shown before what says so
            assert everything(rows)[0] == "held"
            assert "broken" in everything(rows)[1]
