"""Test the parsing logic in parsing.py"""

import dataclasses

import pytest

import cmd2
from cmd2 import (
    constants,
    exceptions,
)
from cmd2 import string_utils as su
from cmd2.parsing import (
    Statement,
    StatementParser,
    shlex_split,
)


@pytest.fixture
def parser():
    return StatementParser(
        terminators=[";", "&"],
        multiline_commands=["multiline"],
        aliases={
            "helpalias": "help",
            "42": "theanswer",
            "l": "!ls -al",
            "anothermultiline": "multiline",
            "fake": "run_pyscript",
        },
        shortcuts={"?": "help", "!": "shell"},
    )


@pytest.fixture
def default_parser():
    return StatementParser()


def test_parse_empty_string(parser) -> None:
    line = ""
    statement = parser.parse(line)
    assert statement == ""
    assert statement.args == statement
    assert statement.raw == line
    assert statement.command == ""
    assert statement.arg_list == []
    assert not statement.multiline_command
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ""
    assert statement.redirect_to == ""
    assert statement.command_and_args == line
    assert statement.argv == statement.arg_list


def test_parse_empty_string_default(default_parser) -> None:
    line = ""
    statement = default_parser.parse(line)
    assert statement == ""
    assert statement.args == statement
    assert statement.raw == line
    assert statement.command == ""
    assert statement.arg_list == []
    assert not statement.multiline_command
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ""
    assert statement.redirect_to == ""
    assert statement.command_and_args == line
    assert statement.argv == statement.arg_list


@pytest.mark.parametrize(
    ("line", "tokens"),
    [
        ("command", ["command"]),
        (constants.COMMENT_CHAR + "comment", []),
        ("not " + constants.COMMENT_CHAR + " a comment", ["not", constants.COMMENT_CHAR, "a", "comment"]),
        ("termbare ; > /tmp/output", ["termbare", ";", ">", "/tmp/output"]),
        ("termbare; > /tmp/output", ["termbare", ";", ">", "/tmp/output"]),
        ("termbare & > /tmp/output", ["termbare", "&", ">", "/tmp/output"]),
        ("termbare& > /tmp/output", ["termbare&", ">", "/tmp/output"]),
        ("help|less", ["help", "|", "less"]),
    ],
)
def test_tokenize_default(default_parser, line, tokens) -> None:
    tokens_to_test = default_parser.tokenize(line)
    assert tokens_to_test == tokens


@pytest.mark.parametrize(
    ("line", "tokens"),
    [
        ("command", ["command"]),
        ("# comment", []),
        ("not " + constants.COMMENT_CHAR + " a comment", ["not", constants.COMMENT_CHAR, "a", "comment"]),
        ("42 arg1 arg2", ["theanswer", "arg1", "arg2"]),
        ("l", ["shell", "ls", "-al"]),
        ("termbare ; > /tmp/output", ["termbare", ";", ">", "/tmp/output"]),
        ("termbare; > /tmp/output", ["termbare", ";", ">", "/tmp/output"]),
        ("termbare & > /tmp/output", ["termbare", "&", ">", "/tmp/output"]),
        ("termbare& > /tmp/output", ["termbare", "&", ">", "/tmp/output"]),
        ("help|less", ["help", "|", "less"]),
        ("l|less", ["shell", "ls", "-al", "|", "less"]),
        # Punctuation inside quotes which are embedded in a token is literal
        ('command --sep=";" next', ["command", '--sep=";"', "next"]),
        ("command --pattern='a|b' | less", ["command", "--pattern='a|b'", "|", "less"]),
        ('command >"out;1.txt"', ["command", ">", '"out;1.txt"']),
        ('command a"b&c"d>e', ["command", 'a"b&c"d', ">", "e"]),
        # A quote without its closing quote in the same token does not hide punctuation
        ("it's;fine", ["it's", ";", "fine"]),
        # shlex ends a token at whitespace unless the token begins with a quote, which leaves these quotes unpaired
        ('command --pattern="a |b"', ["command", '--pattern="a', "|", 'b"']),
        # A pair of apostrophes in one token is a pair of quotes
        ("say don't>can't", ["say", "don't>can't"]),
        # A token is scanned again after a quoted section closes
        ('command a"|"b|c";"d;e', ["command", 'a"|"b', "|", 'c";"d', ";", "e"]),
    ],
)
def test_tokenize(parser, line, tokens) -> None:
    tokens_to_test = parser.tokenize(line)
    assert tokens_to_test == tokens


def test_tokenize_unclosed_quotes(parser) -> None:
    with pytest.raises(exceptions.Cmd2ShlexError):
        _ = parser.tokenize('command with "unclosed quotes')


@pytest.mark.parametrize(
    ("tokens", "command", "args"),
    [([], "", ""), (["command"], "command", ""), (["command", "arg1", "arg2"], "command", "arg1 arg2")],
)
def test_command_and_args(parser, tokens, command, args) -> None:
    (parsed_command, parsed_args) = parser._command_and_args(tokens)
    assert command == parsed_command
    assert args == parsed_args


@pytest.mark.parametrize(
    "line",
    [
        "plainword",
        '"one word"',
        "'one word'",
    ],
)
def test_parse_single_word(parser, line) -> None:
    statement = parser.parse(line)
    assert statement.command == line
    assert statement == ""
    assert statement.args == statement
    assert statement.argv == [su.strip_quotes(line)]
    assert not statement.arg_list
    assert statement.raw == line
    assert not statement.multiline_command
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ""
    assert statement.redirect_to == ""
    assert statement.command_and_args == line


@pytest.mark.parametrize(
    ("line", "terminator"),
    [
        ("termbare;", ";"),
        ("termbare ;", ";"),
        ("termbare&", "&"),
        ("termbare &", "&"),
    ],
)
def test_parse_word_plus_terminator(parser, line, terminator) -> None:
    statement = parser.parse(line)
    assert statement.command == "termbare"
    assert statement == ""
    assert statement.argv == ["termbare"]
    assert not statement.arg_list
    assert statement.terminator == terminator
    assert statement.expanded_command_line == statement.command + statement.terminator


@pytest.mark.parametrize(
    ("line", "terminator"),
    [
        ("termbare;  suffx", ";"),
        ("termbare ;suffx", ";"),
        ("termbare&  suffx", "&"),
        ("termbare &suffx", "&"),
    ],
)
def test_parse_suffix_after_terminator(parser, line, terminator) -> None:
    statement = parser.parse(line)
    assert statement.command == "termbare"
    assert statement == ""
    assert statement.args == statement
    assert statement.argv == ["termbare"]
    assert not statement.arg_list
    assert statement.terminator == terminator
    assert statement.suffix == "suffx"
    assert statement.expanded_command_line == statement.command + statement.terminator + " " + statement.suffix


def test_parse_command_with_args(parser) -> None:
    line = "command with args"
    statement = parser.parse(line)
    assert statement.command == "command"
    assert statement == "with args"
    assert statement.args == statement
    assert statement.argv == ["command", "with", "args"]
    assert statement.arg_list == statement.argv[1:]


def test_parse_command_with_quoted_args(parser) -> None:
    line = 'command with "quoted args" and "some not"'
    statement = parser.parse(line)
    assert statement.command == "command"
    assert statement == 'with "quoted args" and "some not"'
    assert statement.args == statement
    assert statement.argv == ["command", "with", "quoted args", "and", "some not"]
    assert statement.arg_list == ["with", '"quoted args"', "and", '"some not"']


def test_parse_command_with_args_terminator_and_suffix(parser) -> None:
    line = "command with args and terminator; and suffix"
    statement = parser.parse(line)
    assert statement.command == "command"
    assert statement == "with args and terminator"
    assert statement.args == statement
    assert statement.argv == ["command", "with", "args", "and", "terminator"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ";"
    assert statement.suffix == "and suffix"


def test_parse_comment(parser) -> None:
    statement = parser.parse(constants.COMMENT_CHAR + " this is all a comment")
    assert statement.command == ""
    assert statement == ""
    assert statement.args == statement
    assert not statement.argv
    assert not statement.arg_list


def test_parse_embedded_comment_char(parser) -> None:
    command_str = "hi " + constants.COMMENT_CHAR + " not a comment"
    statement = parser.parse(command_str)
    assert statement == constants.COMMENT_CHAR + " not a comment"
    assert statement.args == statement
    assert statement.command == "hi"
    assert statement.argv == shlex_split(command_str)
    assert statement.arg_list == statement.argv[1:]


@pytest.mark.parametrize(
    "line",
    [
        "simple | piped",
        "simple|piped",
    ],
)
def test_parse_simple_pipe(parser, line) -> None:
    statement = parser.parse(line)
    assert statement.command == "simple"
    assert statement == ""
    assert statement.args == statement
    assert statement.argv == ["simple"]
    assert not statement.arg_list
    assert statement.redirector == constants.REDIRECTION_PIPE
    assert statement.redirect_to == "piped"
    assert statement.expanded_command_line == statement.command + " | " + statement.redirect_to


def test_parse_double_pipe_is_not_a_pipe(parser) -> None:
    line = "double-pipe || is not a pipe"
    statement = parser.parse(line)
    assert statement.command == "double-pipe"
    assert statement == "|| is not a pipe"
    assert statement.args == statement
    assert statement.argv == ["double-pipe", "||", "is", "not", "a", "pipe"]
    assert statement.arg_list == statement.argv[1:]
    assert not statement.redirector
    assert not statement.redirect_to


def test_parse_complex_pipe(parser) -> None:
    line = "command with args, terminator&sufx | piped"
    statement = parser.parse(line)
    assert statement.command == "command"
    assert statement == "with args, terminator"
    assert statement.args == statement
    assert statement.argv == ["command", "with", "args,", "terminator"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == "&"
    assert statement.suffix == "sufx"
    assert statement.redirector == constants.REDIRECTION_PIPE
    assert statement.redirect_to == "piped"


@pytest.mark.parametrize(
    ("line", "redirector"),
    [
        ("help > out.txt", ">"),
        ("help>out.txt", ">"),
        ("help >> out.txt", ">>"),
        ("help>>out.txt", ">>"),
    ],
)
def test_parse_redirect(parser, line, redirector) -> None:
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == ""
    assert statement.args == statement
    assert statement.redirector == redirector
    assert statement.redirect_to == "out.txt"
    assert statement.expanded_command_line == statement.command + " " + statement.redirector + " " + statement.redirect_to


@pytest.mark.parametrize(
    "dest",
    [
        "afile.txt",
        "python-cmd2/afile.txt",
    ],
)  # without dashes  # with dashes in path
def test_parse_redirect_with_args(parser, dest) -> None:
    line = f"output into > {dest}"
    statement = parser.parse(line)
    assert statement.command == "output"
    assert statement == "into"
    assert statement.args == statement
    assert statement.argv == ["output", "into"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.redirector == ">"
    assert statement.redirect_to == dest


def test_parse_redirect_append(parser) -> None:
    line = "output appended to >> /tmp/afile.txt"
    statement = parser.parse(line)
    assert statement.command == "output"
    assert statement == "appended to"
    assert statement.args == statement
    assert statement.argv == ["output", "appended", "to"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.redirector == ">>"
    assert statement.redirect_to == "/tmp/afile.txt"


def test_parse_pipe_then_redirect(parser) -> None:
    line = "output into;sufx | pipethrume plz > afile.txt"
    statement = parser.parse(line)
    assert statement.command == "output"
    assert statement == "into"
    assert statement.args == statement
    assert statement.argv == ["output", "into"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ";"
    assert statement.suffix == "sufx"
    assert statement.redirector == constants.REDIRECTION_PIPE
    assert statement.redirect_to == "pipethrume plz > afile.txt"


def test_parse_multiple_pipes(parser) -> None:
    line = "output into;sufx | pipethrume plz | grep blah"
    statement = parser.parse(line)
    assert statement.command == "output"
    assert statement == "into"
    assert statement.args == statement
    assert statement.argv == ["output", "into"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ";"
    assert statement.suffix == "sufx"
    assert statement.redirector == constants.REDIRECTION_PIPE
    assert statement.redirect_to == "pipethrume plz | grep blah"


def test_redirect_then_pipe(parser) -> None:
    line = "help alias > file.txt | grep blah"
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">"
    assert statement.redirect_to == "file.txt"


def test_append_then_pipe(parser) -> None:
    line = "help alias >> file.txt | grep blah"
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">>"
    assert statement.redirect_to == "file.txt"


def test_append_then_redirect(parser) -> None:
    line = "help alias >> file.txt > file2.txt"
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">>"
    assert statement.redirect_to == "file.txt"


def test_redirect_then_append(parser) -> None:
    line = "help alias > file.txt >> file2.txt"
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">"
    assert statement.redirect_to == "file.txt"


@pytest.mark.parametrize("terminator", ["^", "]", "-", "\\", "."])
def test_split_on_punctuation_takes_any_character_as_a_terminator(terminator) -> None:
    """A terminator can be a character which has a meaning in a regular expression."""
    parser = StatementParser(terminators=["&", terminator, "z"])
    line = f'ab{terminator}{terminator}c&d"{terminator}"e'
    assert parser.split_on_punctuation([line]) == ["ab", terminator * 2, "c", "&", f'd"{terminator}"e']


def test_split_on_punctuation_leaves_longer_terminators_whole() -> None:
    """A terminator of several characters is recognized as a token of its own, and does not split one which has its letters."""
    parser = StatementParser(terminators=["END", ";"])
    assert parser.split_on_punctuation(["SEND;END"]) == ["SEND", ";", "END"]


def test_split_on_punctuation_leaves_a_token_which_begins_with_a_quote(parser) -> None:
    assert parser.split_on_punctuation(["'a|b'", '"a|b', '"a"|b', ""]) == ["'a|b'", '"a|b', '"a"|b', ""]


def test_parse_embedded_quoted_punctuation(parser) -> None:
    # An option value such as --sep=";" must not end the command or start a redirection
    statement = parser.parse('export --sep=";" --filter="a|b" > "out.csv"')
    assert statement.command == "export"
    assert statement.args == '--sep=";" --filter="a|b"'
    # Quotes are only stripped from a token which they enclose, so these stay in the arguments
    assert statement.argv == ["export", '--sep=";"', '--filter="a|b"']
    assert statement.terminator == ""
    assert statement.redirector == ">"
    assert statement.redirect_to == '"out.csv"'


def test_redirect_to_quoted_string(parser) -> None:
    line = 'help alias > "file.txt"'
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">"
    assert statement.redirect_to == '"file.txt"'


def test_redirect_to_single_quoted_string(parser) -> None:
    line = "help alias > 'file.txt'"
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">"
    assert statement.redirect_to == "'file.txt'"


def test_redirect_to_empty_quoted_string(parser) -> None:
    line = 'help alias > ""'
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">"
    assert statement.redirect_to == ""


def test_redirect_to_empty_single_quoted_string(parser) -> None:
    line = "help alias > ''"
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == "alias"
    assert statement.args == statement
    assert statement.argv == ["help", "alias"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ">"
    assert statement.redirect_to == ""


def test_parse_redirect_to_paste_buffer(parser) -> None:
    line = "redirect to paste buffer >> "
    statement = parser.parse(line)
    assert statement.command == "redirect"
    assert statement == "to paste buffer"
    assert statement.args == statement
    assert statement.argv == ["redirect", "to", "paste", "buffer"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.redirector == ">>"


def test_parse_redirect_inside_terminator(parser) -> None:
    """The terminator designates the end of the command/arguments portion.
    If a redirector occurs before a terminator, then it will be treated as
    part of the arguments and not as a redirector.
    """
    line = "has > inside;"
    statement = parser.parse(line)
    assert statement.command == "has"
    assert statement == "> inside"
    assert statement.args == statement
    assert statement.argv == ["has", ">", "inside"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ";"


@pytest.mark.parametrize(
    "args",
    [
        "where a >= 1",
        "where a>=1",
        "where a <> 1||b->'c;d'",
        ">=1",
        "'it''s'",
        '"my dir"/*.txt',
        '"my dir" /*.txt',
    ],
)
@pytest.mark.parametrize("line", ["multiline {};", "multiline {}\n\n", "multiline {}", "has {};"])
def test_parse_args_before_terminator_as_typed(parser, line, args) -> None:
    """No whitespace is added where a token has been split, whether at a redirection character or after a closing quote."""
    statement = parser.parse(line.format(args))
    assert statement.args == args
    assert statement.redirector == ""


def test_parse_redirection_character_ends_command(parser) -> None:
    statement = parser.parse("multiline>=1;>out.txt")
    assert statement.command == "multiline"
    assert statement.args == ">=1"
    assert statement.terminator == ";"
    assert statement.redirector == ">"
    assert statement.redirect_to == "out.txt"


@pytest.mark.parametrize(
    "shell_command",
    [
        "grep x 2>&1",
        "cat - file 2>/dev/null | wc",
        "test -f file||echo no",
        'cat "my dir"/*.txt',
    ],
)
def test_parse_pipe_shell_command_as_typed(default_parser, shell_command) -> None:
    statement = default_parser.parse(f"command | {shell_command}")
    assert statement.redirector == constants.REDIRECTION_PIPE
    assert statement.redirect_to == shell_command


@pytest.mark.parametrize(
    ("line", "terminator"),
    [
        ("multiline with | inside;", ";"),
        ("multiline with | inside ;", ";"),
        ("multiline with | inside;;;", ";"),
        ("multiline with | inside;; ;;", ";"),
        ("multiline with | inside&", "&"),
        ("multiline with | inside &;", "&"),
        ("multiline with | inside&&;", "&"),
        ("multiline with | inside &; &;", "&"),
    ],
)
def test_parse_multiple_terminators(parser, line, terminator) -> None:
    statement = parser.parse(line)
    assert statement.multiline_command
    assert statement == "with | inside"
    assert statement.args == statement
    assert statement.argv == ["multiline", "with", "|", "inside"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == terminator


def test_parse_unfinished_multiliine_command(parser) -> None:
    line = "multiline has > inside an unfinished command"
    statement = parser.parse(line)
    assert statement.multiline_command
    assert statement.command == "multiline"
    assert statement == "has > inside an unfinished command"
    assert statement.args == statement
    assert statement.argv == ["multiline", "has", ">", "inside", "an", "unfinished", "command"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == ""


def test_parse_basic_multiline_command(parser) -> None:
    line = "multiline foo\nbar\n\n"
    statement = parser.parse(line)
    assert statement.multiline_command
    assert statement.command == "multiline"
    assert statement == "foo bar"
    assert statement.args == statement
    assert statement.argv == ["multiline", "foo", "bar"]
    assert statement.arg_list == ["foo", "bar"]
    assert statement.raw == line
    assert statement.terminator == "\n"


@pytest.mark.parametrize(
    ("line", "terminator"),
    [
        ("multiline has > inside;", ";"),
        ("multiline has > inside;;;", ";"),
        ("multiline has > inside;; ;;", ";"),
        ("multiline has > inside &", "&"),
        ("multiline has > inside & &", "&"),
    ],
)
def test_parse_multiline_command_ignores_redirectors_within_it(parser, line, terminator) -> None:
    statement = parser.parse(line)
    assert statement.multiline_command
    assert statement == "has > inside"
    assert statement.args == statement
    assert statement.argv == ["multiline", "has", ">", "inside"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == terminator


def test_parse_multiline_terminated_by_empty_line(parser) -> None:
    line = "multiline command ends\n\n"
    statement = parser.parse(line)
    assert statement.multiline_command
    assert statement.command == "multiline"
    assert statement == "command ends"
    assert statement.args == statement
    assert statement.argv == ["multiline", "command", "ends"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.terminator == "\n"


@pytest.mark.parametrize(
    ("line", "terminator"),
    [
        ('multiline command "with\nembedded newline";', ";"),
        ('multiline command "with\nembedded newline";;;', ";"),
        ('multiline command "with\nembedded newline";; ;;', ";"),
        ('multiline command "with\nembedded newline" &', "&"),
        ('multiline command "with\nembedded newline" & &', "&"),
        ('multiline command "with\nembedded newline"\n\n', "\n"),
    ],
)
def test_parse_multiline_with_embedded_newline(parser, line, terminator) -> None:
    statement = parser.parse(line)
    assert statement.multiline_command
    assert statement.command == "multiline"
    assert statement == 'command "with\nembedded newline"'
    assert statement.args == statement
    assert statement.argv == ["multiline", "command", "with\nembedded newline"]
    assert statement.arg_list == ["command", '"with\nembedded newline"']
    assert statement.terminator == terminator


def test_parse_multiline_ignores_terminators_in_quotes(parser) -> None:
    line = 'multiline command "with term; ends" now\n\n'
    statement = parser.parse(line)
    assert statement.multiline_command
    assert statement.command == "multiline"
    assert statement == 'command "with term; ends" now'
    assert statement.args == statement
    assert statement.argv == ["multiline", "command", "with term; ends", "now"]
    assert statement.arg_list == ["command", '"with term; ends"', "now"]
    assert statement.terminator == "\n"


def test_parse_command_with_unicode_args(parser) -> None:
    line = "drink café"
    statement = parser.parse(line)
    assert statement.command == "drink"
    assert statement == "café"
    assert statement.args == statement
    assert statement.argv == ["drink", "café"]
    assert statement.arg_list == statement.argv[1:]


def test_parse_unicode_command(parser) -> None:
    line = "café au lait"
    statement = parser.parse(line)
    assert statement.command == "café"
    assert statement == "au lait"
    assert statement.args == statement
    assert statement.argv == ["café", "au", "lait"]
    assert statement.arg_list == statement.argv[1:]


def test_parse_redirect_to_unicode_filename(parser) -> None:
    line = "dir home > café"
    statement = parser.parse(line)
    assert statement.command == "dir"
    assert statement == "home"
    assert statement.args == statement
    assert statement.argv == ["dir", "home"]
    assert statement.arg_list == statement.argv[1:]
    assert statement.redirector == ">"
    assert statement.redirect_to == "café"


def test_parse_unclosed_quotes(parser) -> None:
    with pytest.raises(exceptions.Cmd2ShlexError):
        _ = parser.tokenize("command with 'unclosed quotes")


def test_empty_statement_raises_exception() -> None:
    app = cmd2.Cmd()
    with pytest.raises(exceptions.EmptyStatement):
        app._complete_statement("")

    with pytest.raises(exceptions.EmptyStatement):
        app._complete_statement(" ")


@pytest.mark.parametrize(
    ("line", "command", "args"),
    [
        ("helpalias", "help", ""),
        ("helpalias mycommand", "help", "mycommand"),
        ("42", "theanswer", ""),
        ("42 arg1 arg2", "theanswer", "arg1 arg2"),
        ("!ls", "shell", "ls"),
        ("!ls -al /tmp", "shell", "ls -al /tmp"),
        ("l", "shell", "ls -al"),
    ],
)
def test_parse_alias_and_shortcut_expansion(parser, line, command, args) -> None:
    statement = parser.parse(line)
    assert statement.command == command
    assert statement == args
    assert statement.args == statement


def test_parse_alias_on_multiline_command(parser) -> None:
    line = "anothermultiline has > inside an unfinished command"
    statement = parser.parse(line)
    assert statement == "has > inside an unfinished command"
    assert statement.args == statement
    assert statement.multiline_command
    assert statement.command == "multiline"
    assert statement.terminator == ""


@pytest.mark.parametrize(
    ("line", "redirector"),
    [
        ("helpalias > out.txt", ">"),
        ("helpalias>out.txt", ">"),
        ("helpalias >> out.txt", ">>"),
        ("helpalias>>out.txt", ">>"),
    ],
)
def test_parse_alias_redirection(parser, line, redirector) -> None:
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == ""
    assert statement.args == statement
    assert statement.redirector == redirector
    assert statement.redirect_to == "out.txt"


@pytest.mark.parametrize(
    "line",
    [
        "helpalias | less",
        "helpalias|less",
    ],
)
def test_parse_alias_pipe(parser, line) -> None:
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == ""
    assert statement.args == statement
    assert statement.redirector == constants.REDIRECTION_PIPE
    assert statement.redirect_to == "less"


@pytest.mark.parametrize(
    "line",
    [
        "helpalias;",
        "helpalias;;",
        "helpalias;; ;",
        "helpalias ;",
        "helpalias ; ;",
        "helpalias ;; ;",
    ],
)
def test_parse_alias_terminator_no_whitespace(parser, line) -> None:
    statement = parser.parse(line)
    assert statement.command == "help"
    assert statement == ""
    assert statement.args == statement
    assert statement.terminator == ";"


def test_parse_command_only_command_and_args(parser) -> None:
    line = "help history"
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "help"
    assert partial_statement.args == "history"
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == line


def test_parse_command_only_strips_line(parser) -> None:
    line = "  help history  "
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "help"
    assert partial_statement.args == "history"
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == line.strip()


def test_parse_command_only_expands_alias(parser) -> None:
    line = 'fake foobar.py "somebody.py'
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "run_pyscript"
    assert partial_statement.args == 'foobar.py "somebody.py'
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == 'run_pyscript foobar.py "somebody.py'


def test_parse_command_only_expands_shortcuts(parser) -> None:
    line = "!cat foobar.txt"
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "shell"
    assert partial_statement.args == "cat foobar.txt"
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == "shell cat foobar.txt"


def test_parse_command_only_quoted_args(parser) -> None:
    line = 'l "/tmp/directory with spaces/doit.sh"'
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "shell"
    assert partial_statement.args == 'ls -al "/tmp/directory with spaces/doit.sh"'
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == line.replace("l", "shell ls -al")


def test_parse_command_only_unclosed_quote(parser) -> None:
    # Quoted trailing spaces will be preserved
    line = 'command with unclosed "quote     '
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "command"
    assert partial_statement.args == 'with unclosed "quote     '
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == line


@pytest.mark.parametrize(
    ("line", "args"),
    [
        ("helpalias > out.txt", "> out.txt"),
        ("helpalias>out.txt", ">out.txt"),
        ("helpalias >> out.txt", ">> out.txt"),
        ("helpalias>>out.txt", ">>out.txt"),
        ("help|less", "|less"),
        ("helpalias;", ";"),
        ("help ;;", ";;"),
        ("help; ;;", "; ;;"),
    ],
)
def test_parse_command_only_specialchars(parser, line, args) -> None:
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "help"
    assert partial_statement.args == args
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == "help" + " " + args


@pytest.mark.parametrize(
    "line",
    [
        "",
        ";",
        ";;",
        ";; ;",
        "&",
        "& &",
        " && &",
        ">",
        "'",
        '"',
        "|",
    ],
)
def test_parse_command_only_empty(parser, line) -> None:
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == ""
    assert partial_statement.args == ""
    assert partial_statement.raw == line
    assert not partial_statement.multiline_command
    assert partial_statement.command_and_args == ""


def test_parse_command_only_multiline(parser) -> None:
    line = 'multiline with partially "open quotes and no terminator'
    partial_statement = parser.parse_command_only(line)
    assert partial_statement.command == "multiline"
    assert partial_statement.args == 'with partially "open quotes and no terminator'
    assert partial_statement.raw == line
    assert partial_statement.multiline_command
    assert partial_statement.command_and_args == line


def test_statement_initialization() -> None:
    string = "alias"
    statement = cmd2.Statement(string)
    assert statement == string
    assert statement.args == statement
    assert statement.raw == ""
    assert statement.command == ""
    assert isinstance(statement.arg_list, list)
    assert statement.arg_list == ["alias"]
    assert isinstance(statement.argv, list)
    assert not statement.argv
    assert not statement.multiline_command
    assert statement.terminator == ""
    assert statement.suffix == ""
    assert statement.redirector == ""
    assert statement.redirect_to == ""


def test_statement_is_immutable() -> None:
    string = "foo"
    statement = cmd2.Statement(string)
    assert statement == string
    assert statement.args == statement
    assert statement.raw == ""
    with pytest.raises(dataclasses.FrozenInstanceError):
        statement.args = "bar"
    with pytest.raises(dataclasses.FrozenInstanceError):
        statement.raw = "baz"


def test_statement_as_dict(parser) -> None:
    # Make sure to_dict() results can be restored to identical Statement
    statement = parser.parse("!ls > out.txt")
    assert statement == Statement.from_dict(statement.to_dict())

    statement = parser.parse("!ls | grep text")
    assert statement == Statement.from_dict(statement.to_dict())

    statement = parser.parse("multiline arg; suffix")
    assert statement == Statement.from_dict(statement.to_dict())

    # from_dict() should raise KeyError if required field is missing
    statement = parser.parse("command")
    statement_dict = statement.to_dict()
    del statement_dict["args"]

    with pytest.raises(KeyError):
        Statement.from_dict(statement_dict)


def test_is_valid_command_invalid(mocker, parser) -> None:
    # Non-string command
    valid, errmsg = parser.is_valid_command(5)
    assert not valid
    assert "must be a string" in errmsg

    mock = mocker.MagicMock()
    valid, errmsg = parser.is_valid_command(mock)
    assert not valid
    assert "must be a string" in errmsg

    # Empty command
    valid, errmsg = parser.is_valid_command("")
    assert not valid
    assert "cannot be an empty string" in errmsg

    # Start with the comment character
    valid, errmsg = parser.is_valid_command(constants.COMMENT_CHAR)
    assert not valid
    assert "cannot start with the comment character" in errmsg

    # Starts with shortcut
    valid, errmsg = parser.is_valid_command("!ls")
    assert not valid
    assert "cannot start with a shortcut" in errmsg

    # Contains whitespace
    valid, errmsg = parser.is_valid_command("shell ls")
    assert not valid
    assert "cannot contain: whitespace, quotes," in errmsg

    # Contains a quote
    valid, errmsg = parser.is_valid_command('"shell"')
    assert not valid
    assert "cannot contain: whitespace, quotes," in errmsg

    # Contains a redirector
    valid, errmsg = parser.is_valid_command(">shell")
    assert not valid
    assert "cannot contain: whitespace, quotes," in errmsg

    # Contains a terminator
    valid, errmsg = parser.is_valid_command(";shell")
    assert not valid
    assert "cannot contain: whitespace, quotes," in errmsg


def test_is_valid_command_valid(parser) -> None:
    # Valid command
    valid, errmsg = parser.is_valid_command("shell")
    assert valid
    assert not errmsg

    # Subcommands can start with shortcut
    valid, errmsg = parser.is_valid_command("!subcmd", is_subcommand=True)
    assert valid
    assert not errmsg


def test_macro_normal_arg_pattern() -> None:
    # This pattern matches digits surrounded by exactly 1 brace on a side and 1 or more braces on the opposite side
    from cmd2.parsing import (
        MacroArg,
    )

    pattern = MacroArg.macro_normal_arg_pattern

    # Valid strings
    matches = pattern.findall("{5}")
    assert matches == ["{5}"]

    matches = pattern.findall("{233}")
    assert matches == ["{233}"]

    matches = pattern.findall("{{{{{4}")
    assert matches == ["{4}"]

    matches = pattern.findall("{2}}}}}")
    assert matches == ["{2}"]

    matches = pattern.findall("{3}{4}{5}")
    assert matches == ["{3}", "{4}", "{5}"]

    matches = pattern.findall("{3} {4} {5}")
    assert matches == ["{3}", "{4}", "{5}"]

    matches = pattern.findall("{3} {{{4} {5}}}}")
    assert matches == ["{3}", "{4}", "{5}"]

    matches = pattern.findall("{3} text {4} stuff {5}}}}")
    assert matches == ["{3}", "{4}", "{5}"]

    # Unicode digit
    matches = pattern.findall("{\N{ARABIC-INDIC DIGIT ONE}}")
    assert matches == ["{\N{ARABIC-INDIC DIGIT ONE}}"]

    # Invalid strings
    matches = pattern.findall("5")
    assert not matches

    matches = pattern.findall("{5")
    assert not matches

    matches = pattern.findall("5}")
    assert not matches

    matches = pattern.findall("{{5}}")
    assert not matches

    matches = pattern.findall("{5text}")
    assert not matches


def test_macro_escaped_arg_pattern() -> None:
    # This pattern matches digits surrounded by 2 or more braces on both sides
    from cmd2.parsing import (
        MacroArg,
    )

    pattern = MacroArg.macro_escaped_arg_pattern

    # Valid strings
    matches = pattern.findall("{{5}}")
    assert matches == ["{{5}}"]

    matches = pattern.findall("{{233}}")
    assert matches == ["{{233}}"]

    matches = pattern.findall("{{{{{4}}")
    assert matches == ["{{4}}"]

    matches = pattern.findall("{{2}}}}}")
    assert matches == ["{{2}}"]

    matches = pattern.findall("{{3}}{{4}}{{5}}")
    assert matches == ["{{3}}", "{{4}}", "{{5}}"]

    matches = pattern.findall("{{3}} {{4}} {{5}}")
    assert matches == ["{{3}}", "{{4}}", "{{5}}"]

    matches = pattern.findall("{{3}} {{{4}} {{5}}}}")
    assert matches == ["{{3}}", "{{4}}", "{{5}}"]

    matches = pattern.findall("{{3}} text {{4}} stuff {{5}}}}")
    assert matches == ["{{3}}", "{{4}}", "{{5}}"]

    # Unicode digit
    matches = pattern.findall("{{\N{ARABIC-INDIC DIGIT ONE}}}")
    assert matches == ["{{\N{ARABIC-INDIC DIGIT ONE}}}"]

    # Invalid strings
    matches = pattern.findall("5")
    assert not matches

    matches = pattern.findall("{{5")
    assert not matches

    matches = pattern.findall("5}}")
    assert not matches

    matches = pattern.findall("{5}")
    assert not matches

    matches = pattern.findall("{{5text}}")
    assert not matches
