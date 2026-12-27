"""How many columns of its row a line has taken which output is in the middle of."""

import pytest

from cmd2.toolbar.line_in_progress import LineInProgress


def line(*pieces: str, columns: int = 10) -> LineInProgress:
    """A line after output has been written in pieces."""
    made = LineInProgress()
    for piece in pieces:
        made.add(piece, columns)
    return made


@pytest.mark.parametrize(
    ("pieces", "full"),
    [
        ([], False),
        (["x" * 9], False),
        (["x" * 10], True),
        (["x" * 4, "x" * 6], True),
        (["x" * 11], False),
        (["x" * 20], True),
        # Only the last line counts, and a carriage return starts it again
        (["x" * 10 + "\n"], False),
        (["x" * 3 + "\n" + "x" * 10], True),
        (["x" * 3, "\r", "x" * 10], True),
        # What is not shown takes no room
        (["\x1b[31m" + "x" * 10 + "\x1b[0m\x1b[K"], True),
        (["\x1b]8;;http://example.com\x1b\\" + "x" * 10 + "\x1b]8;;\x07\x1b[?25l"], True),
        (["x" * 10 + "\x07"], True),
        # Characters which take two columns, one or none of them left over
        (["\u5e83" * 5], True),
        (["x" + "\u5e83" * 4], False),
        (["x" + "\u5e83" * 5], False),
        (["x" + "\u5e83" * 5 + "x" * 8], True),
        # A tab goes on to the next stop, and no further than the last column. A backspace goes back.
        (["\txx"], True),
        (["x\txx"], True),
        (["x" * 8 + "\t"], False),
        (["|", "\b/", "\b-", "\b" + "x" * 10], True),
        # The command has put the cursor somewhere itself, until it starts a line
        (["x\x1b[5C" + "x" * 9], False),
        (["\x1b[2;3H" + "x" * 10], False),
        (["\x1b[2;3H" + "x" * 10, "\n" + "x" * 10], True),
        (["\x1b[Z" + "x" * 10], False),
    ],
)
def test_a_full_row_is_known(pieces, full) -> None:
    made = line(*pieces)
    assert made.fills_its_row(10) is full
    assert made.may_fill_its_row(10) is False


def test_a_line_which_is_cleared_is_empty() -> None:
    made = line("\x1b[5C\U0001f44d" + "x" * 8)
    made.clear()
    made.add("x" * 10, 10)
    assert made.fills_its_row(10) is True


@pytest.mark.parametrize("columns", [1, 2, 3])
def test_a_terminal_of_hardly_any_columns_is_no_error(columns) -> None:
    made = line("\t\u5e83\tx\U0001f44d", columns=columns)
    assert isinstance(made.may_fill_its_row(columns), bool)


@pytest.mark.parametrize(
    ("pieces", "may_be_full"),
    [
        (["\U0001f44d"], False),
        (["\U0001f44d" + "x" * 5], False),
        # Two columns, and up to two more or less
        (["\U0001f44d" + "x" * 6], True),
        (["\U0001f44d" + "x" * 8], True),
        (["\U0001f44d" + "x" * 10], True),
        (["\U0001f44d" + "x" * 11], False),
        # A skin tone, a joiner and a variation selector each belong to the character before
        (["\u2764\ufe0f" + "x" * 7], True),
        (["\U0001f44d" + "x" * 8, "\n"], False),
    ],
)
def test_emoji_leave_it_in_doubt_near_the_end_of_a_row(pieces, may_be_full) -> None:
    """Terminals do not agree on their width."""
    made = line(*pieces)
    assert made.may_fill_its_row(10) is may_be_full
    assert made.fills_its_row(10) is False
