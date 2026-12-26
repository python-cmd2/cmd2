"""The frame a prompt ends with, which leaves the line that was typed on the screen.

An application asks for another frame when one could not be drawn. The last one has nothing after
it: what it does not draw is lost, and the output of the command goes where the line should be.
"""

import itertools
import threading

import pytest
from prompt_toolkit.output.vt100 import Vt100_Output

from .test_integration_terminal import resize, wait_for
from .test_reserved_lines import COUNTS, Rows


@pytest.fixture
def make_rows():
    """Make applications which are closed when the test is over."""
    made: list[Rows] = []

    def make(*args, **kwargs) -> Rows:
        made.append(Rows(*args, **kwargs))
        return made[-1]

    yield make
    for rows in made:
        rows.harness.close()


def submit(rows: Rows, before_the_last_frame, *, prompt: str = "TEST> ", another_frame: bool = False) -> None:
    """Answer a main prompt, and have something happen between Enter and the frame the prompt ends with.

    The line is on the screen by then. What happens is done on the prompt's own thread, where
    nothing else can run until that frame has been drawn.

    :param another_frame: whether the prompt has time to draw another frame before that one
    """
    typed = "typed line"
    ui = rows.app.main_session.app
    pipe = rows.harness.pipe
    steps = [lambda: pipe.send_text(typed), lambda: pipe.send_text("\n")]

    def ready(app) -> None:
        drawn = app.current_buffer.text == typed
        if app.renderer._min_available_height > 0 and steps and (len(steps) == 2 or drawn):
            steps.pop(0)()

    exit_application = ui.exit

    def exit_then(*args, **kwargs) -> None:
        if another_frame:
            before_the_last_frame()
            ui._redraw()
        exit_application(*args, **kwargs)
        if not another_frame:
            before_the_last_frame()

    ui.after_render += ready
    ui.exit = exit_then
    watchdog = threading.Timer(5, pipe.close)
    watchdog.daemon = True
    watchdog.start()
    try:
        assert rows.app._read_raw_input(prompt, rows.app.main_session) == typed
    finally:
        watchdog.cancel()
        watchdog.join()
        ui.after_render -= ready
        del ui.exit


SIZES = [(16, 80), (32, 80), (24, 60), (24, 110)]


#: A prompt of two lines, whose cursor is not on the row it starts on.
PROMPT = "first\nTEST> "


def output_then_prompt(rows: Rows, before_the_last_frame, **kwargs) -> None:
    """Fill the screen, answer a prompt on the last rows above the toolbar, and run a command which prints."""
    with rows.app._command_toolbar_context():
        rows.write("".join(f"old {number}\n" for number in range(30)))
    submit(rows, before_the_last_frame, **{"prompt": PROMPT, **kwargs})
    with rows.app._command_toolbar_context():
        rows.write("new 0\nnew 1\n")
        # Before the next prompt would do it
        assert wait_for(lambda: rows.band == rows.names)


def everything(rows: Rows) -> list[str]:
    """What the terminal shows and has scrolled off, without the reserved rows."""
    return [row for row in rows.scrolled_off + rows.shown[: -rows.lines] if row]


def expected(prompt: str = PROMPT) -> list[str]:
    """What it should show, in order."""
    return [f"old {number}" for number in range(30)] + f"{prompt}typed line".split("\n") + ["new 0", "new 1"]


@pytest.mark.parametrize("lines", COUNTS)
@pytest.mark.parametrize(("height", "width"), SIZES)
class TestResizedAfterEnter:
    def test_before_the_last_frame(self, make_rows, lines, height, width) -> None:
        """The size is found to have changed as the frame is drawn, and where the prompt starts is no longer known."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            output_then_prompt(rows, lambda: resize(rows.harness, rows.terminal, height, width))
            assert everything(rows) == expected()
            assert rows.is_reserved(height)

    def test_and_heard_of_before_the_last_frame(self, make_rows, lines, height, width) -> None:
        """prompt-toolkit has erased the prompt and asked where the cursor is, and the reply has yet to be read."""
        rows = make_rows(lines)

        def resized() -> None:
            resize(rows.harness, rows.terminal, height, width)
            rows.app.main_session.app._on_resize()

        with rows.app._reserved_toolbar_context():
            output_then_prompt(rows, resized)
            assert everything(rows) == expected()
            assert rows.is_reserved(height)

    def test_as_the_last_frame_is_drawn(self, make_rows, lines, height, width) -> None:
        """The frame was laid out for the old size, and is not to be sent."""
        rows = make_rows(lines)
        with rows.app._reserved_toolbar_context():
            bridge = rows.app.reserved_toolbar.bridge

            def resize_once_prepared() -> None:
                prepare = bridge.prepare

                def prepared_then_resized(*args, **kwargs):
                    prepared = prepare(*args, **kwargs)
                    del bridge.prepare
                    resize(rows.harness, rows.terminal, height, width)
                    return prepared

                bridge.prepare = prepared_then_resized

            output_then_prompt(rows, resize_once_prepared)
            assert everything(rows) == expected()
            assert rows.is_reserved(height)


@pytest.mark.parametrize("lines", COUNTS)
def test_the_terminal_does_not_take_it_at_first(make_rows, lines) -> None:
    """It is drawn again, from where the cursor was before it."""
    rows = make_rows(lines)
    with rows.app._reserved_toolbar_context():
        bridge = rows.app.reserved_toolbar.bridge
        output = rows.app.reserved_toolbar.display.output
        commit = bridge.commit

        def flush() -> None:
            del output.flush
            rows.harness.backend._buffer.clear()
            raise OSError("not now")

        def commit_failing(prepared) -> bool:
            del bridge.commit
            output.flush = flush
            return commit(prepared)

        def fail_once() -> None:
            bridge.forget_prompt_anchor()
            bridge.commit = commit_failing

        output_then_prompt(rows, fail_once)
        assert "flush" not in vars(output)
        assert everything(rows) == expected()


@pytest.mark.parametrize("lines", COUNTS)
@pytest.mark.parametrize("erased", [False, True])
def test_the_terminal_changes_hands_as_it_is_prepared(make_rows, lines, erased) -> None:
    """What was prepared is not drawn, and has not moved the cursor. Neither has an erase, which is part of it."""
    rows = make_rows(lines)
    with rows.app._reserved_toolbar_context():
        bridge = rows.app.reserved_toolbar.bridge
        render = bridge._originals["render"]

        def interrupted(*args) -> None:
            bridge._originals["render"] = render
            if erased:
                rows.app.main_session.app.renderer.erase()
            render(*args)
            bridge.forget_prompt_anchor()
            bridge.require_resynchronization("another program had the terminal")

        output_then_prompt(rows, lambda: bridge._originals.update(render=interrupted))
        assert bridge._originals["render"] is render
        assert everything(rows) == expected()


@pytest.mark.parametrize("lines", COUNTS)
def test_a_window_which_is_never_the_same_size_twice(make_rows, lines) -> None:
    """The frame is given up in the end, and with it what is on the screen, but not what was typed."""
    rows = make_rows(lines)
    with rows.app._reserved_toolbar_context():
        bridge = rows.app.reserved_toolbar.bridge
        prepare = bridge.prepare
        heights = itertools.cycle([23, 24])

        def prepared_then_resized(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            resize(rows.harness, rows.terminal, next(heights), 80)
            return prepared

        def keep_resizing() -> None:
            bridge.prepare = prepared_then_resized

        submit(rows, keep_resizing)
        del bridge.prepare
        rows.read_prompt()
        assert rows.is_reserved(rows.terminal.screen.lines)
        assert rows.band == rows.names


@pytest.mark.parametrize("lines", COUNTS)
@pytest.mark.parametrize("heard_twice", [False, True])
def test_the_reply_to_a_request_is_waited_for(make_rows, lines, heard_twice) -> None:
    """Unread, a reply would be echoed over the command's output, or be taken for something typed.

    prompt-toolkit looks at the size of the terminal now and then besides being told of a new one, and
    asks once more if it does so just then. A slow machine gives it the time.
    """
    rows = make_rows(lines)
    renderer = rows.app.main_session.app.renderer
    replies: list[str] = []
    wait_for_replies = renderer.wait_for_cpr_responses

    def resized() -> None:
        # The frame which follows asks where the cursor is, and the terminal is slow to reply
        rows.terminal.screen.write_process_input = replies.append
        resize(rows.harness, rows.terminal, 20, 80)
        if heard_twice:
            rows.app.main_session.app._on_resize()

    async def reply_late(*args) -> None:
        # The application has drawn its last frame, and reads on only for what it is known to have asked for
        assert len(replies) > heard_twice
        assert len(renderer._waiting_for_cpr_futures) == len(replies)
        rows.harness.pipe.send_text("".join(replies))
        await wait_for_replies(*args)
        assert not renderer.waiting_for_cpr
        replies.clear()

    renderer.wait_for_cpr_responses = reply_late
    with rows.app._reserved_toolbar_context():
        submit(rows, resized, another_frame=True)
        assert replies == []


@pytest.mark.parametrize("lines", COUNTS)
@pytest.mark.parametrize("prompt", ["TEST> ", PROMPT])
@pytest.mark.parametrize("submitted", [True, False])
def test_a_console_which_reports_the_cursor_itself(make_rows, monkeypatch, lines, prompt, submitted) -> None:
    """The row the cursor is on is not the row the prompt starts on when it has more than one."""
    rows = make_rows(lines)
    monkeypatch.setattr(Vt100_Output, "responds_to_cpr", False)
    monkeypatch.setattr(
        Vt100_Output,
        "get_rows_below_cursor_position",
        lambda self: rows.terminal.screen.lines - rows.terminal.screen.cursor.y,
    )
    with rows.app._reserved_toolbar_context():
        ui = rows.app.main_session.app

        def resized() -> None:
            resize(rows.harness, rows.terminal, 20, 80)

        if not submitted:
            # Heard of by the next frame, before the poll which has prompt-toolkit erase the prompt
            def resize_once(app) -> None:
                if app.current_buffer.text == "typed line":
                    ui.after_render -= resize_once
                    resized()
                    app.invalidate()

            ui.after_render += resize_once
        output_then_prompt(rows, resized if submitted else lambda: None, prompt=prompt)
        assert everything(rows) == expected(prompt)
