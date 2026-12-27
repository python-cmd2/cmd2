"""How many columns of its row a line has taken which output is in the middle of."""

import pytest

from cmd2.toolbar.line_in_progress import LineInProgress, first_shown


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
        # Resetting the attributes can choose a character set too, as "tput sgr0" does
        (["\x1b[1m" + "x" * 8 + "\x1b(B\x1b[m"], False),
        (["\x1b[1m" + "x" * 10 + "\x1b(B\x1b[m"], True),
        (["\x1b=\x1b[?1h\x1b[s\x1b7\x1b[2 q" + "x" * 10 + "\x1b>\x1b[?2004l"], True),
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
        # A backspace does not go back to the row above, and a tab does not go on to the row below
        (["x" * 10 + "|\b"], False),
        (["x" * 10 + "|\b", "\b" + "x" * 10], True),
        (["x" * 10 + "\t"], True),
        # Accents and other marks belong to the character before, and so does what follows a wide emoji
        (["e\u0301" * 10], True),
        (["\u0e19\u0e49\u0e33" * 5], True),
        (["\U0001f7e9" * 5], True),
        (["\U0001f7e9" * 4 + "x"], False),
        (["\u2705\ufe0f" * 5], True),
        # The command has put the cursor somewhere itself, until it starts a line
        (["x\x1b[5C" + "x" * 9], False),
        (["x" * 5 + "\x1b[2C" + "xx"], False),
        (["\x1b[2;3H" + "x" * 10], False),
        (["\x1b[2;3H" + "x" * 10, "\n" + "x" * 10], True),
        (["\x1b[Z" + "x" * 10], False),
        (["x\x1b[4b" + "x" * 5], False),
        (["\x1b[2;5r" + "x" * 10], False),
        (["\x1b[?6h" + "x" * 10], False),
        (["\x1b[?25;7l" + "x" * 10], False),
        (["\x1b#8" + "x" * 10], False),
        # Terminals do not go back by as many columns from a row which is full
        (["x" * 10 + "\b" + "x"], False),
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
        # A sequence which a terminal shows as one emoji, or as each of those it is made of
        (["\U0001f468\u200d\U0001f4bb" + "x" * 5], False),
        (["\U0001f468\u200d\U0001f4bb" + "x" * 6], True),
        (["\U0001f468\u200d\U0001f4bb" + "x" * 7], False),
        # The same terminal does the same with each of them: they take 4 columns, or 8
        (["\U0001f468\u200d\U0001f4bb" * 2 + "x" * 2], True),
        (["\U0001f468\u200d\U0001f4bb" * 2 + "x" * 4], False),
        (["\U0001f468\u200d\U0001f4bb" * 2 + "x" * 6], True),
        # But it can join these, and not those: 3 columns, 4, 5 or 6
        (["\U0001f468\u200d\U0001f4bb\u2764\ufe0f" + "x" * 3], False),
        (["\U0001f468\u200d\U0001f4bb\u2764\ufe0f" + "x" * 4], True),
        (["\U0001f468\u200d\U0001f4bb\u2764\ufe0f" + "x" * 5], True),
        (["\U0001f468\u200d\U0001f4bb\u2764\ufe0f" + "x" * 8], False),
        (["\U0001f468\u200d", "\U0001f4bb", "x" * 8], True),
        (["\U0001f468\u200d\U0001f4bb" + "x" * 9], False),
        # A skin tone, a variation selector which makes it an emoji, a flag, and a mark which can have a column of its own
        (["\U0001f44d\U0001f3fd" + "x" * 8], True),
        (["\u2764\ufe0f" + "x" * 8], True),
        (["\u2764\ufe0f" + "x" * 7], False),
        (["\U0001f1fa\U0001f1f8" + "x" * 7], False),
        (["\U0001f1fa\U0001f1f8" + "x" * 8], True),
        (["\u0928\u093e" + "x" * 9], True),
        (["\U0001f44d\U0001f3fd" + "x" * 8, "\n"], False),
    ],
)
def test_emoji_made_of_several_leave_it_in_doubt_at_the_end_of_a_row(pieces, may_be_full) -> None:
    """Terminals do not agree on their width."""
    made = line(*pieces)
    assert made.may_fill_its_row(10) is may_be_full
    if may_be_full:
        assert made.fills_its_row(10) is False


@pytest.mark.parametrize("step", ["\U0001f7e9", "\u2714\ufe0f", "\U0001f1fa\U0001f1f8", "e\u0301", "\u0928\u093e"])
def test_a_line_of_many_emoji_is_not_in_doubt_all_the_time(step) -> None:
    """The toolbar waits while it is, and a command can show its progress with one for each step."""
    made = LineInProgress()
    in_doubt = 0
    for _ in range(200):
        made.add(step, 80)
        in_doubt += made.may_fill_its_row(80)
    assert in_doubt < 20
    made.add("\n" + step, 80)
    assert made.may_fill_its_row(80) is False


def test_all_kinds_of_emoji_in_a_line_leave_it_followed() -> None:
    made = line("\U0001f468\u200d\U0001f4bb\U0001f44d\U0001f3fd\u2764\ufe0f\U0001f1fa\U0001f1f8\u0928\u093e" * 50, columns=80)
    in_doubt = 0
    for _ in range(80):
        made.add("x", 80)
        in_doubt += made.may_fill_its_row(80)
    assert 0 < in_doubt <= 32


@pytest.mark.parametrize("columns", [6, 5, 20])
@pytest.mark.parametrize("more", [0, 2])
def test_a_line_is_lost_when_the_terminal_gets_another_width(columns, more) -> None:
    """Some terminals wrap the line again, and others leave it as it is."""
    made = line("x" * 12)
    assert made.fills_its_row(columns) is False
    made.add("x" * (columns - more), columns)
    assert made.fills_its_row(columns) is False
    made.add("\n" + "x" * columns, columns)
    assert made.fills_its_row(columns) is True


def test_an_empty_line_is_known_at_any_width() -> None:
    made = line("x" * 10 + "\n")
    made.add("x" * 6, 6)
    assert made.fills_its_row(6) is True


@pytest.mark.parametrize(
    ("before", "column", "after", "full"),
    [
        ([], 4, ["x" * 6], True),
        ([], 4, ["x" * 10], False),
        ([], 0, ["x" * 10], True),
        # Output does not wait to be told
        (["xx", "\tx"], 4, ["x"], True),
        (["xx"], 0, ["x" * 8], True),
        (["xx\n"], 4, ["x" * 10], True),
        (["\x1b[5C"], 4, ["x" * 6], False),
        # A row which is full is in the last column too, and then it is not known which it is
        ([], 9, ["x"], False),
    ],
)
def test_a_line_can_begin_in_a_column_which_is_told_later(before, column, after, full) -> None:
    made = LineInProgress()
    made.begin_in_unknown_column()
    for piece in before:
        made.add(piece, 10)
    made.place(column, 10)
    for piece in after:
        made.add(piece, 10)
    assert made.fills_its_row(10) is full


def test_a_line_whose_column_is_never_told_is_not_kept() -> None:
    """A terminal may not answer, and a command can write any amount without ending a line."""
    made = LineInProgress()
    made.begin_in_unknown_column()
    for _ in range(100):
        made.add("x" * 1000, 10)
    assert made.fills_its_row(10) is True
    made.place(4, 10)
    assert made.fills_its_row(10) is True


def test_a_line_which_is_lost_is_unknown_until_the_next() -> None:
    made = line("x" * 10)
    made.lose()
    assert made.fills_its_row(10) is False
    made.add("x" * 10, 10)
    assert made.fills_its_row(10) is False
    made.add("\n" + "x" * 10, 10)
    assert made.fills_its_row(10) is True


@pytest.mark.parametrize(
    ("pieces", "cell"),
    [
        (["x" * 9 + "e"], "e"),
        (["x" * 9, "e", "\u0301"], "e\u0301"),
        (["x" * 8 + "\u5e83"], "\u5e83"),
        # Its colors may have been others
        (["x" * 9 + "e\x1b[0m"], ""),
        (["x" * 9 + "e", "\x1b[0m"], ""),
        (["x" * 9 + "e\x07"], ""),
        (["x" * 9 + "e\n"], ""),
    ],
)
def test_the_last_cell_is_known_while_nothing_comes_after_it(pieces, cell) -> None:
    assert line(*pieces).last_cell == cell


@pytest.mark.parametrize(
    ("data", "first"),
    [
        ("abc", "a"),
        ("\x1b[31m\x1b]8;;http://example.com\x07abc", "a"),
        ("\x1b[?25h\x1b(B\x1b[m\x1b[K\x1b=abc", "a"),
        ("\u0301", "\u0301"),
        ("", ""),
        ("\x1b[0m", ""),
        ("\nabc", ""),
        ("\x1b[?25h\rabc", ""),
        ("\x1b[Habc", ""),
        ("\x7fabc", ""),
    ],
)
def test_what_is_shown_first(data, first) -> None:
    assert first_shown(data) == first
