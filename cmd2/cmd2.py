"""cmd2 - quickly build feature-rich and user-friendly interactive command line applications in Python.

cmd2 is a tool for building interactive command line applications in Python. Its goal is to make it quick and easy for
developers to build feature-rich and user-friendly interactive command line applications. It provides a simple API which
is an extension of Python's built-in cmd module. cmd2 provides a wealth of features on top of cmd to make your life easier
and eliminates much of the boilerplate code which would be necessary when using cmd.

Extra features include:
- Searchable command history (commands: "history")
- Run commands from file, save to file, edit commands in file
- Multi-line commands
- Special-character shortcut commands (beyond cmd's "?" and "!")
- Settable environment parameters
- Parsing commands with `argparse` argument parsers (flags)
- Redirection to file or paste buffer (clipboard) with > or >>
- Bash-style ``select`` available

Note: cmd2 redirection only captures output directed to self.stdout (e.g., via self.poutput()).
Standard print() calls write directly to sys.stdout and are not captured. However, print() calls
within pyscripts and the interactive Python shell are treated as command output and sent to
self.stdout, allowing them to be captured.

GitHub: https://github.com/python-cmd2/cmd2
Documentation: https://cmd2.readthedocs.io/
"""

# This module has many imports, quite a few of which are only
# infrequently utilized. To reduce the initial overhead of
# import this module, many of these imports are lazy-loaded
# i.e. we only import the module when we use it.
import argparse
import asyncio
import contextlib
import copy
import dataclasses
import datetime as dt
import functools
import glob
import inspect
import io
import os
import pydoc
import re
import sys
import tempfile
import threading
import time
import tokenize
from code import InteractiveConsole
from collections import deque
from collections.abc import (
    Callable,
    Collection,
    Container,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import (
    dataclass,
    field,
)
from types import FrameType
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    ClassVar,
    NamedTuple,
    TextIO,
    TypeVar,
    cast,
)

from prompt_toolkit import (
    filters,
    print_formatted_text,
)
from prompt_toolkit.application import Application, AppSession, create_app_session, get_app, get_app_or_none, get_app_session
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import Completer, DummyCompleter
from prompt_toolkit.formatted_text import ANSI, AnyFormattedText
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import DummyInput, create_input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPress, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Window, walk
from prompt_toolkit.layout.containers import ConditionalContainer, FloatContainer
from prompt_toolkit.output import DummyOutput, Output, create_output
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.shortcuts import CompleteStyle, PromptSession, choice
from prompt_toolkit.shortcuts.choice_input import ChoiceInput
from prompt_toolkit.styles import DynamicStyle
from prompt_toolkit.utils import is_dumb_terminal
from rich.console import (
    Group,
    JustifyMethod,
    RenderableType,
)
from rich.highlighter import ReprHighlighter
from rich.pretty import Pretty
from rich.rule import Rule
from rich.style import (
    Style,
    StyleType,
)
from rich.table import (
    Column,
    Table,
)
from rich.text import Text
from rich.traceback import Traceback

from . import (
    argparse_completer,
    argparse_utils,
    command_toolbar,
    constants,
    plugin,
    utils,
)
from . import rich_utils as ru
from . import string_utils as su
from .argparse_utils import (
    ArgparseCommandSpec,
    Cmd2ArgumentParser,
    ParserSource,
    SubcommandRecord,
    SubcommandSpec,
)
from .clipboard import (
    get_paste_buffer,
    write_to_paste_buffer,
)
from .command_set import CommandSet
from .completion import (
    Choices,
    CompletionItem,
    Completions,
)
from .constants import (
    COMMAND_FUNC_PREFIX,
    COMPLETER_FUNC_PREFIX,
    HELP_FUNC_PREFIX,
)
from .decorators import (
    as_subcommand_to,
    with_argparser,
)
from .exceptions import (
    Cmd2ShlexError,
    CommandSetRegistrationError,
    CompletionError,
    ConsoleBrokenPipeError,
    EmbeddedConsoleExit,
    EmptyStatement,
    IncompleteStatement,
    MacroError,
    PassThroughException,
    RedirectionError,
    SkipPostcommandHooks,
)
from .history import (
    NO_HISTORY_ITEMS,
    NO_MATCHING_HISTORY_ITEMS,
    History,
    HistoryFormatError,
    HistoryIndexError,
    HistoryItem,
)
from .parsing import (
    Macro,
    MacroArg,
    Statement,
    StatementParser,
    shlex_split,
)
from .rich_utils import (
    Cmd2BaseConsole,
    Cmd2ExceptionConsole,
    Cmd2GeneralConsole,
    Cmd2SimpleTable,
    TextGroup,
)
from .styles import Cmd2Style
from .theme import get_pt_theme
from .toolbar.reserved_toolbar import ReservedToolbar, native_toolbar_container
from .toolbar.selection import select_toolbar_mode
from .toolbar_mode import ToolbarMode, _validate_reserved_lines, _validate_toolbar_mode
from .types import (
    BoundCommandFunc,
    BoundCompleter,
    CmdOrSet,
    CmdOrSetT,
    UnboundChoicesProvider,
    UnboundCompleter,
)

try:
    if sys.platform == "win32":
        from prompt_toolkit.output.win32 import NoConsoleScreenBufferError
    else:
        # Trigger the except block for non-Windows platforms
        raise ImportError  # noqa: TRY301
except ImportError:

    class NoConsoleScreenBufferError(Exception):  # type: ignore[no-redef, unused-ignore]
        """Dummy exception to use when prompt_toolkit.output.win32.NoConsoleScreenBufferError is not available."""

        def __init__(self, msg: str = "") -> None:
            """Initialize NoConsoleScreenBufferError custom exception instance."""
            super().__init__(msg)


from .pt_utils import (
    Cmd2Completer,
    Cmd2History,
    Cmd2Lexer,
    _CompletionKeyEvent,
    join_surrogate_pairs,
    pt_filter_style,
    pt_resolve_color_depth,
)
from .utils import (
    Settable,
    get_defining_class,
    get_types,
    strip_doc_annotations,
    suggest_similar,
)

if TYPE_CHECKING:  # pragma: no cover
    from prompt_toolkit.buffer import Buffer

    from ._mcp_server import McpServer


# Errors raised when prompt-toolkit can't use a terminal. For example, GitHub Actions on Windows reports
# isatty() as True but has no real console.
_TERMINAL_INIT_ERRORS = (NoConsoleScreenBufferError, AttributeError, ValueError)


class _SavedCmd2Env:
    """cmd2 environment settings that are backed up when entering an interactive Python shell."""

    def __init__(self) -> None:
        self.history: list[str] = []
        self.completer: Callable[[str, int], str | None] | None = None


class DisabledCommand(NamedTuple):
    """Stores data about a disabled command.

    This data is used to restore its functions when the command is enabled.
    """

    command_func: BoundCommandFunc[...]
    help_func: Callable[[], Any] | None
    completer_func: BoundCompleter | None


class CommandParsers:
    """Create and store all command method argument parsers for a given Cmd instance.

    Parser creation and retrieval are accomplished through the get() method.
    """

    def __init__(self, cmd_app: "Cmd") -> None:
        """Initialize CommandParsers.

        :param cmd_app: the Cmd instance whose parsers are being managed
        """
        self._cmd_app = cmd_app

        # Keyed by the id of the spec which the argparse decorator gave the method. Wrapping a method changes its
        # address but keeps its spec, and methods which one function made have the same qualified name but not the
        # same spec. Each spec is stored so that no later one can get its id.
        self._parsers: dict[int, tuple[ArgparseCommandSpec, Cmd2ArgumentParser]] = {}

        # What to_describe() has built for a method which has no parser of its own yet, or why it could not.
        self._to_describe: dict[int, tuple[ArgparseCommandSpec, Cmd2ArgumentParser | Exception]] = {}

    @staticmethod
    def _get_spec(command_method: BoundCommandFunc[...]) -> ArgparseCommandSpec | None:
        """Return the spec of a command method, or None if it's not an argparse-based one.

        The argparse decorators pass their own function here, which is not bound, so the spec is read from it
        directly: Cmd.get_argparse_command_spec() is given only bound methods.
        """
        if not getattr(command_method, "__name__", "").startswith(COMMAND_FUNC_PREFIX):
            return None
        spec: ArgparseCommandSpec | None = getattr(command_method, constants.ARGPARSE_COMMAND_ATTR_SPEC, None)
        return spec

    def __contains__(self, command_method: BoundCommandFunc[...]) -> bool:
        """Return whether a given method's parser is in self.

        If the parser does not yet exist, it will be created if applicable.
        This is basically for checking if a method is argarse-based.
        """
        parser = self.get(command_method)
        return bool(parser)

    def get(self, command_method: BoundCommandFunc[...]) -> Cmd2ArgumentParser | None:
        """Return a given method's parser or None if the method is not argparse-based.

        If the parser does not yet exist, it will be created.
        """
        spec = self._get_spec(command_method)
        if spec is None:
            return None

        if id(spec) not in self._parsers:
            self._parsers[id(spec)] = (spec, self._build(command_method, spec))
            self._to_describe.pop(id(spec), None)

        return self._parsers[id(spec)][1]

    def to_describe(self, command_method: BoundCommandFunc[...]) -> Cmd2ArgumentParser | None:
        """Return a parser to describe a given method by, or None if the method is not argparse-based.

        It is the method's own, if that exists. If not, it is one which the method will not use, since a factory may
        depend on what other commands do before the method is first used. That one is only built once, even if it fails.

        :raises Exception: whatever the factory raised, or a RuntimeError if it called sys.exit(). That ends the
                           application when the command is used, but to describe the command must not.
        """
        spec = self._get_spec(command_method)
        if spec is None:
            return None
        if id(spec) in self._parsers:
            return self._parsers[id(spec)][1]

        # Read it once: completion can run on another thread, where get() may build the method's own and remove this one.
        described = self._to_describe.get(id(spec))
        if described is None:
            built: Cmd2ArgumentParser | Exception
            try:
                built = self._build(command_method, spec)
            except Exception as ex:  # noqa: BLE001 - a factory may raise anything, and it is raised again below
                built = ex
            except SystemExit as ex:
                if ex.code in (129, 143):  # what termination_signal_handler() exits with for SIGHUP and SIGTERM
                    raise  # it only happened to come while the factory ran
                built = RuntimeError(f"its parser factory exited: {ex}")
            described = self._to_describe[id(spec)] = (spec, built)

        found = described[1]
        if isinstance(found, Exception):
            raise found.with_traceback(None)  # or its traceback would get longer each time
        return found

    def _build(self, command_method: BoundCommandFunc[...], spec: ArgparseCommandSpec) -> Cmd2ArgumentParser:
        """Build a new parser for a given method."""
        command = command_method.__name__[len(COMMAND_FUNC_PREFIX) :]
        owner = self._cmd_app.find_commandset_for_command(command) or self._cmd_app
        parser = self._cmd_app._build_parser(owner, spec.parser_source)

        # To ensure accurate usage strings, recursively update 'prog' values
        # within the parser to match the command name.
        parser.update_prog(command)

        # If the description has not been set, then use the method docstring if one exists
        if parser.description is None and command_method.__doc__:
            parser.description = strip_doc_annotations(command_method.__doc__)
        return parser

    def remove(self, command_method: BoundCommandFunc[...]) -> None:
        """Remove a given method's parser if it exists."""
        spec_id = id(self._get_spec(command_method))
        self._parsers.pop(spec_id, None)
        self._to_describe.pop(spec_id, None)


@dataclass(kw_only=True)
class AsyncAlert:
    """Contents of an asynchronous alert which display while user is at prompt.

    :param msg: an optional printable object (including Rich renderables) to be
                printed above the prompt.
    :param soft_wrap: Enable soft wrap mode. This only applies with msg is not None.
                      Defaults to True. See print_to() docstring for more details on
                      this parameter.
    :param prompt: an optional string to dynamically replace the current prompt.

    :ivar timestamp: monotonic creation time of the alert. If an alert was created
                     before the current prompt was rendered, its prompt data is ignored
                     to avoid a stale display, but its msg data will still be displayed.
    """

    msg: Any | None = None
    soft_wrap: bool = True
    prompt: str | None = None
    timestamp: float = field(default_factory=time.monotonic, init=False)


@dataclass
class _ConsoleCache(threading.local):
    """Thread-local storage for cached Rich consoles used by core print methods."""

    stdout: Cmd2BaseConsole | None = None
    stderr: Cmd2BaseConsole | None = None

    def clear(self) -> None:
        """Forget this thread's consoles."""
        self.stdout = self.stderr = None


class _DisplayProtection:
    """Keep a Ctrl-C from interrupting work which has to be finished, whichever handler SIGINT has.

    That is work on a display, and on the streams which a command's output goes to.

    Cmd.sigint_protection tells cmd2's own handler to raise nothing, and only cmdloop() installs that one. Where ppaged()
    or a command is called without it, Python's handler raises KeyboardInterrupt wherever the main thread is, which could
    leave a display running, or the main prompt's application with a display's settings. A Ctrl-C which arrives meanwhile
    is passed on to such a handler once the work is done.

    Signals are handled on the main thread, so there is nothing to keep one from interrupting on another. Protection is
    not taken there, since it would have the main thread, which does something else, miss a Ctrl-C.
    """

    def __init__(self, cmd: "Cmd") -> None:
        self._cmd = cmd
        self._main_thread = threading.main_thread().ident
        # These are used only on the main thread.
        self._depth = 0
        self._other_handler = command_toolbar.OtherSigintHandler(cmd)

    def __enter__(self) -> None:
        if threading.get_ident() != self._main_thread:
            return
        # This comes first, for cmd2's handler to raise nothing from here on.
        self._cmd.sigint_protection.__enter__()
        try:
            if self._depth == 0:
                self._other_handler.hold_off()
            self._depth += 1
        except BaseException:
            # Another handler can raise until it has been replaced.
            self._cmd.sigint_protection.__exit__()
            raise

    def __exit__(self, *args: object) -> None:
        if threading.get_ident() != self._main_thread:
            return
        self._depth -= 1
        outermost = self._depth == 0
        # From here on cmd2's handler can raise, and another one once it is back in place.
        self._cmd.sigint_protection.__exit__()
        if outermost:
            self._other_handler.put_back()

    def finishing(self, step: Callable[[], None]) -> "_Finishing":
        """Return a context manager which takes a step under protection as its block ends. Enter it twice."""
        return _Finishing(self, step)

    def interruptible(self) -> "_Interruptible":
        """Return a context manager for a part of the work which can take long, such as waiting for a process."""
        return _Interruptible(self)

    def lift(self) -> None:
        """Let a handler which is held off act on a Ctrl-C, unless there is other protected work around this."""
        if threading.get_ident() == self._main_thread and self._depth == 1:
            self._other_handler.put_back()

    def resume(self) -> None:
        """Hold the handler off again."""
        if threading.get_ident() == self._main_thread and self._depth == 1:
            self._other_handler.hold_off()


class _Finishing:
    """Take a step under signal protection as a block ends, wherever a Ctrl-C arrives, one time only.

    Enter it twice, as in ``with finish, finish:``. A Ctrl-C can raise KeyboardInterrupt as Python enters any function.
    That goes for __exit__(), as it does for whatever a finally block calls, so it can come before there is protection to
    hold it off. The outer one takes the step when that has cut the inner one short.
    """

    def __init__(self, protection: _DisplayProtection, step: Callable[[], None]) -> None:
        self._protection = protection
        self._step = step
        self._taken = False

    def __enter__(self) -> None:
        pass

    def __exit__(self, *args: object) -> None:
        with self._protection:
            if not self._taken:
                self._taken = True
                self._step()


class _Interruptible:
    """Let a handler other than cmd2's act on a Ctrl-C within protected work, for a part of it which can take long.

    cmd2's own handler needs no such thing. Under protection it raises nothing, but it does pass a Ctrl-C on to the
    process which is waited for.

    This is no generator. One which a Ctrl-C keeps from ending would end once it is freed, and hold off the handler then,
    with nothing left to put it back.
    """

    def __init__(self, protection: _DisplayProtection) -> None:
        self._protection = protection

    def __enter__(self) -> None:
        self._protection.lift()

    def __exit__(self, *args: object) -> None:
        self._protection.resume()


class _PagerFailure(threading.local):
    """Whether the toolbar failed while the pager was open in the command which runs on the current thread."""

    # None outside a command.
    in_command: bool | None = None


class Cmd:
    """An easy but powerful framework for writing line-oriented command interpreters.

    Extends the Python Standard Library's cmd package by adding a lot of useful features
    to the out of the box configuration.

    Line-oriented command interpreters are often useful for test harnesses, internal tools, and rapid prototypes.
    """

    DEFAULT_COMPLETEKEY: ClassVar[str] = "tab"
    DEFAULT_EDITOR: ClassVar[str | None] = utils.find_editor()
    DEFAULT_PROMPT: ClassVar[str] = "(Cmd) "

    # Default category for commands defined in this class which have
    # not been explicitly categorized with the @with_category decorator.
    # This value is inherited by subclasses but they can set their own
    # DEFAULT_CATEGORY to place their commands into a custom category.
    # Subclasses can also reassign cmd2.Cmd.DEFAULT_CATEGORY to rename
    # the category used for the framework's built-in commands.
    DEFAULT_CATEGORY: ClassVar[str] = "Cmd2 Commands"

    # Header for table listing help topics not related to a command.
    MISC_HEADER: ClassVar[str] = "Miscellaneous Help Topics"

    def __init__(
        self,
        completekey: str | None = None,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        *,
        allow_cli_args: bool = True,
        allow_clipboard: bool = True,
        allow_redirection: bool = True,
        auto_load_commands: bool = False,
        auto_suggest: bool = True,
        bottom_toolbar_mode: ToolbarMode = ToolbarMode.OFF,
        bottom_toolbar_reserved_lines: int = 1,
        complete_in_thread: bool = True,
        command_sets: Iterable[CommandSet[Any]] | None = None,
        enable_rprompt: bool = False,
        include_ipy: bool = False,
        include_py: bool = False,
        intro: RenderableType = "",
        mcp_port: int | None = None,
        mcp_name: str = "cmd2 application",
        mcp_leave_out: Collection[str] = (),
        multiline_commands: Iterable[str] | None = None,
        persistent_history_file: str = "",
        persistent_history_length: int = 1000,
        refresh_interval: float = 0.0,
        shortcuts: Mapping[str, str] | None = None,
        silence_startup_script: bool = False,
        startup_script: str = "",
        suggest_similar_command: bool = False,
        terminators: Iterable[str] | None = None,
    ) -> None:
        """Easy but powerful framework for writing line-oriented command interpreters, extends Python's cmd package.

        :param completekey: name of a completion key, default to 'tab'. (If None or an empty string, 'tab' is used)
        :param stdin: alternate input file object, if not specified, sys.stdin is used
        :param stdout: alternate output file object, if not specified, sys.stdout is used
        :param allow_cli_args: if ``True``, then [cmd2.Cmd.__init__][] will process command
                               line arguments as either commands to be run. This should be
                               set to ``False`` if your application parses its own command line
                               arguments.
        :param allow_clipboard: If False, cmd2 will disable clipboard interactions
        :param allow_redirection: If ``False``, prevent output redirection and piping to shell
                                  commands. This parameter prevents redirection and piping, but
                                  does not alter parsing behavior. A user can still type
                                  redirection and piping tokens, and they will be parsed as such
                                  but they won't do anything.
        :param auto_load_commands: If True, cmd2 will check for all subclasses of `CommandSet`
                                   that are currently loaded by Python and automatically
                                   instantiate and register all commands. If False, CommandSets
                                   must be manually installed with `register_command_set`.
        :param auto_suggest: If True, cmd2 will provide fish shell style auto-suggestions
                            based on history. User can press right-arrow key to accept the
                            provided suggestion.
        :param complete_in_thread: if ``True``, then completion will run in a separate thread.
        :param command_sets: Provide CommandSet instances to load during cmd2 initialization.
                             This allows CommandSets with custom constructor parameters to be
                             loaded.  This also allows the a set of CommandSets to be provided
                             when `auto_load_commands` is set to False
        :param bottom_toolbar_mode: how the bottom toolbar is rendered, as a
                                    [cmd2.ToolbarMode][] or its lowercase name,
                                    such as ``"auto"``.
                                    ``ToolbarMode.OFF``, the default, disables it. Other modes
                                    enable it at the main prompt and during commands; override
                                    ``get_bottom_toolbar()`` to define its content.
                                    ``ToolbarMode.LEGACY`` redraws it with the prompt.
                                    ``ToolbarMode.RESERVED`` keeps it in terminal rows
                                    withheld from scrolling and raises ``ValueError`` where
                                    that is not available; ``ToolbarMode.AUTO`` uses reserved
                                    rendering only on qualified terminals and falls back
                                    silently. Reserved rendering is experimental and not yet a
                                    supported configuration.
        :param bottom_toolbar_reserved_lines: how many terminal rows reserved rendering keeps for the
                                              toolbar, from 0 to 3. Each line of the toolbar's
                                              content goes on a row of its own. The number does not
                                              change with the content, and does not apply to legacy
                                              rendering, which takes as many rows as the content
                                              needs. ``0`` disables the toolbar, as
                                              ``ToolbarMode.OFF`` does.
        :param enable_rprompt: if ``True``, enables a right prompt while at the main prompt.
                               Override ``get_rprompt()`` to define its content.
        :param include_ipy: should the "ipy" command be included for an embedded IPython shell
        :param include_py: should the "py" command be included for an embedded Python shell
        :param intro: introduction to display at startup
        :param mcp_port: enable the read-only, loopback MCP server on this port during cmdloop().
                         Use 0 for an available port. The default, None, disables MCP.
                         Install the optional ``cmd2[mcp]`` extra to run the server.
        :param mcp_name: application name reported to MCP clients
        :param mcp_leave_out: command names to exclude from MCP discovery
        :param multiline_commands: Iterable of commands allowed to accept multi-line input
        :param persistent_history_file: file path to load a persistent cmd2 command history from
        :param persistent_history_length: max number of history items to write
                                          to the persistent history file
        :param refresh_interval: How often, in seconds, to refresh the UI. Defaults to 0.0.
                                 prompt-toolkit already refreshes the UI every time a key is pressed.
                                 Set this value if you need the UI to update automatically without
                                 user input (e.g., for displaying a clock or background status
                                 updates in the bottom toolbar).
        :param shortcuts: Mapping containing shortcuts for commands. If not supplied,
                          then defaults to constants.DEFAULT_SHORTCUTS. If you do not want
                          any shortcuts, pass None and an empty dictionary will be created.
        :param silence_startup_script: if ``True``, then the startup script's output will be
                                       suppressed. Anything written to stderr will still display.
        :param startup_script: file path to a script to execute at startup
        :param suggest_similar_command: if ``True``, then when a command is not found,
                                        [cmd2.Cmd][] will look for similar commands and suggest them.
        :param terminators: Iterable of characters that terminate a command. These are mainly
                            intended for terminating multiline commands, but will also
                            terminate single-line commands. If not supplied, the default
                            is a semicolon. If your app only contains single-line commands
                            and you want terminators to be treated as literals by the parser,
                            then set this to None.
        """
        self._mcp: McpServer | None = None

        # Check if py or ipy need to be disabled in this instance
        if not include_py:
            setattr(self, "do_py", None)  # noqa: B010
        if not include_ipy:
            setattr(self, "do_ipy", None)  # noqa: B010

        # initialize plugin system
        # needs to be done before we most of the other stuff below
        self._initialize_plugin_system()

        # Configure a few defaults
        self.prompt: str = self.DEFAULT_PROMPT
        self.intro = intro

        if not completekey:
            completekey = self.DEFAULT_COMPLETEKEY

        # What to use for standard input
        if stdin is not None:
            self.stdin = stdin
        else:
            self.stdin = sys.stdin

        # Standard output stream. The interactive UI remains attached to this initial
        # stream even when self.stdout is temporarily swapped during command output
        # redirection.
        if stdout is not None:
            self.stdout = stdout
        else:
            self.stdout = sys.stdout

        # Attributes which should NOT be dynamically settable via the set command at runtime
        self.allow_redirection = allow_redirection  # Security setting to prevent redirection of stdout

        # If True, cmd2 treats redirected input (pipes/files) as an interactive session.
        # It will display the prompt before reading each line to synchronize with
        # automation tools (like Pexpect) and will skip echoing the input to prevent
        # duplicate prompts in the output.
        self.interactive_pipe = False

        # Attributes which ARE dynamically settable via the set command at runtime
        self.debug = False
        self.echo = False
        self.editor = self.DEFAULT_EDITOR
        self.quiet = False  # Do not suppress nonessential output
        self.scripts_add_to_history = True  # Scripts and pyscripts add commands to history
        self.timing = False  # Prints elapsed time for each command

        # Default settings for Rich tracebacks created by format_exception().
        # This dictionary can contain any parameter accepted by the
        # rich.traceback.Traceback class. You can modify it to adjust
        # the detail and layout of tracebacks.
        self.traceback_kwargs: dict[str, Any] = {
            "width": 100,
            "code_width": None,  # Show all code characters
            "show_locals": False,
            "max_frames": 100,
            "word_wrap": True,  # Wrap long lines of code instead of truncate
            "indent_guides": True,
        }

        # Cached Rich consoles used by core print methods.
        self._console_cache = _ConsoleCache()

        # The maximum number of items to display in a completion table. If the number of completion
        # suggestions exceeds this number, then no table will appear.
        self.max_completion_table_items: int = 50

        # The maximum number of completion results to display in a single column (CompleteStyle.COLUMN).
        # If the number of results exceeds this, CompleteStyle.MULTI_COLUMN will be used.
        self.max_column_completion_results: int = 7

        # A dictionary mapping settable names to their Settable instance
        self._settables: dict[str, Settable] = {}
        self._always_prefix_settables: bool = False

        # CommandSet containers
        self._installed_command_sets: set[CommandSet[Any]] = set()
        self._cmd_to_command_sets: dict[str, CommandSet[Any]] = {}

        self.build_settables()

        # Use as prompt for multiline commands on the 2nd+ line of input
        self.continuation_prompt: str = "> "

        # Allow access to your application in embedded Python shells and pyscripts via self
        self.self_in_py = False

        # Commands to exclude from the help menu and completion
        self.hidden_commands = ["_eof", "_relative_run_script"]

        # Initialize history from a persistent history file (if present)
        self.persistent_history_file = ""
        self._persistent_history_length = persistent_history_length
        self._initialize_history(persistent_history_file)

        # How the bottom toolbar is rendered. Validated here rather than at the first prompt
        # so that a typo fails where it was written.
        self._bottom_toolbar_mode = _validate_toolbar_mode(bottom_toolbar_mode)
        self._bottom_toolbar_reserved_lines = _validate_reserved_lines(bottom_toolbar_reserved_lines)
        if not self._bottom_toolbar_reserved_lines:
            # A toolbar with no lines is no toolbar. The mode alone says so from here on.
            self._bottom_toolbar_mode = ToolbarMode.OFF
        self._reserved_toolbar: ReservedToolbar | None = None
        # A command display whose thread did not stop when it was asked to. It still owns the
        # terminal, so nothing may be handed the terminal until it lets go.
        self._display_holding_terminal: command_toolbar.CommandToolbar | None = None

        # Create the main PromptSession
        self.main_session = self._create_main_session(
            auto_suggest=auto_suggest,
            complete_in_thread=complete_in_thread,
            completekey=completekey,
            enable_rprompt=enable_rprompt,
            refresh_interval=refresh_interval,
        )
        if enable_rprompt:
            self._hide_rprompt_when_done(self.main_session)

        # The session currently holding focus (either the main REPL or a command's
        # custom prompt). Completion and UI logic should reference this variable
        # to ensure they modify the correct session state.
        self.active_session = self.main_session
        self._command_toolbar: command_toolbar.CommandToolbar | None = None
        self._display_protection = _DisplayProtection(self)
        # A temporary display reserves the terminal from before start() until stop() has restored it.
        # The lock of the condition is what a with statement takes. A Ctrl-C which arrives as that enters the condition
        # itself, which is written in Python, can leave the lock held for good. A lock written in C has no such gap.
        self._pager_lock = threading.RLock()
        self._pager_condition = threading.Condition(self._pager_lock)
        self._pager_display: command_toolbar.CommandToolbar | None = None
        # The thread which reserved that display, and the one starting the command toolbar while it does. Each can reach
        # suspend_bottom_toolbar() before it gives its reservation up, such as through a stream it writes to.
        self._pager_display_owner: int | None = None
        self._command_toolbar_starting: int | None = None
        # The threads which keep displays off the terminal, once for each time they do. It changes while the lock is held.
        self._toolbar_suspensions: list[int] = []
        # Set once a toolbar fails to start, so the failure is reported only once
        self._command_toolbar_disabled = False
        # Whether the user was told that it is disabled because a display did not stop
        self._stuck_display_reported = False

        # Commands to exclude from the history command
        self.exclude_from_history = ["_eof", "history"]

        # Dictionary of macro names and their values
        self.macros: dict[str, Macro] = {}

        # Keeps track of typed command history in the Python shell
        self._py_history: list[str] = []

        # The name by which Python environments refer to the PyBridge to call app commands
        self.py_bridge_name = "app"

        # Defines app-specific variables/functions available in Python shells and pyscripts
        self.py_locals: dict[str, Any] = {}

        # True if running inside a Python shell or pyscript, False otherwise
        self._in_py = False

        self.statement_parser: StatementParser = StatementParser(
            terminators=terminators, multiline_commands=multiline_commands, shortcuts=shortcuts
        )

        # Stores results from the last command run to enable usage of results in Python shells and pyscripts
        self.last_result: Any = None

        # Used by run_script command to store current script dir as a LIFO queue to support _relative_run_script command
        self._script_dir: list[str] = []

        # Context manager used to protect critical sections in the main thread from stopping due to a KeyboardInterrupt
        self.sigint_protection: utils.ContextFlag = utils.ContextFlag()

        # If the current command created a process to pipe to, then this will be a ProcReader object.
        # Otherwise it will be None. It's used to know when a pipe process can be killed and/or waited upon.
        self._cur_pipe_proc_reader: utils.ProcReader | None = None

        # Used to keep track of whether we are redirecting or piping output. This includes the output of a command which
        # one whose output is redirected runs, as a script does.
        self._redirecting = False

        # Whether a Ctrl-C has left the prompt to be put on a line by itself once the command has ended
        self._line_interrupted = False

        # Set text which prints right before all of the help tables are listed.
        self.doc_leader = ""

        # The error that prints when no help information can be found
        self.help_error = "No help on {}"

        # The error that prints when a non-existent command is run
        self.default_error = "{} is not a recognized command, alias, or macro."

        # If non-empty, this string will be displayed if a broken pipe error occurs
        self.broken_pipe_warning = ""

        # Commands that will run at the beginning of the command loop
        self._startup_commands: list[str] = []

        # Store initial termios settings to restore after each command.
        # This is a faster way of accomplishing what "stty sane" does.
        self._initial_termios_settings: list[Any] | None = None
        if not sys.platform.startswith("win") and self.stdin.isatty():
            try:
                import io
                import termios

                self._initial_termios_settings = termios.tcgetattr(self.stdin.fileno())
            except (ImportError, io.UnsupportedOperation, termios.error):
                # This can happen if termios isn't available or stdin is a pseudo-TTY
                self._initial_termios_settings = None

        # If a startup script is provided and exists, then execute it in the startup commands
        if startup_script:
            startup_script = os.path.abspath(os.path.expanduser(startup_script))
            if os.path.exists(startup_script):
                script_cmd = f"run_script {su.quote(startup_script)}"
                if silence_startup_script:
                    script_cmd += f" {constants.REDIRECTION_OVERWRITE} {os.devnull}"
                self._startup_commands.append(script_cmd)

        # Check for command line args
        if allow_cli_args:
            parser = argparse_utils.DEFAULT_ARGUMENT_PARSER()
            _callopts, callargs = parser.parse_known_args()

            # If commands were supplied at invocation, then add them to the command queue
            if callargs:
                self._startup_commands.extend(callargs)

        # Whether ppaged() uses the built-in pager, which keeps the bottom toolbar visible, and not the external
        # pager commands below. The external pager of Windows always wraps, and can lose text which is not ASCII.
        self.use_builtin_pager = self._bottom_toolbar_mode is not ToolbarMode.OFF or sys.platform.startswith("win")

        # Set once the built-in pager could not be given a display of its own, which is then not tried again.
        self._pager_display_disabled = False
        # A callback failure after startup only affects the current command, and commands can overlap on two threads.
        self._pager_failure = _PagerFailure()

        # Set the pager(s) for use when displaying output using a pager
        if sys.platform.startswith("win"):
            self.pager = self.pager_chop = "more"
        else:
            # Here is the meaning of the various flags we are using with the less command:
            # -S causes lines longer than the screen width to be chopped (truncated) rather than wrapped
            # -R causes ANSI "style" escape sequences to be output in raw form (i.e. colors are displayed)
            # -X disables sending the termcap initialization and deinitialization strings to the terminal
            # -F causes less to automatically exit if the entire file can be displayed on the first screen
            self.pager = "less -RXF"
            self.pager_chop = "less -SRXF"

        # Pager commands which the shell could not run. Each is tried, and reported by the shell, only once.
        self._unrunnable_pagers: set[str] = set()

        # This boolean flag stores whether cmd2 will allow clipboard related features
        self.allow_clipboard = allow_clipboard

        # This determines the value returned by cmdloop() when exiting the application
        self.exit_code = 0

        # Commands disabled during specific application states
        # Key: Command name | Value: DisabledCommand object
        # NOTE: Use disable_command() and enable_command() to modify this dictionary.
        self.disabled_commands: dict[str, DisabledCommand] = {}

        # Categories of commands to be disabled
        # Key: Category name | Value: Message to display
        # NOTE: Use disable_category() and enable_category() to modify this dictionary.
        self.disabled_categories: dict[str, str] = {}

        # Command parsers for this Cmd instance.
        self.command_parsers: CommandParsers = CommandParsers(self)

        # Members related to printing asynchronous alerts
        self._alert_queue: deque[AsyncAlert] = deque()
        self._alert_condition = threading.Condition()
        self._alert_allowed = False
        self._alert_shutdown = False
        self._alert_thread: threading.Thread | None = None
        self._alert_prompt_timestamp: float = 0.0  # Uses time.monotonic()

        # Members related to setting the window title. The lock is reentrant so a signal handler which sets the title
        # while the main thread is writing one doesn't deadlock. Such a nested call only records its title, and the
        # outer call writes it next.
        self._window_title_lock = threading.RLock()
        self._pending_window_title: str | None = None
        self._writing_window_title = False

        # The prompt loop on which a title callback is queued but hasn't run yet. Later titles set while it's queued
        # only replace the pending title, which that callback writes.
        self._window_title_callback_loop: asyncio.AbstractEventLoop | None = None

        # The stdout this app was created with. When the main session uses a DummyOutput, titles are written to it if
        # it's a terminal, including while a command's output is redirected. See _get_window_title_fallback_output().
        self._window_title_stdout: TextIO = self.stdout
        self._window_title_fallback_checked = False
        self._window_title_fallback_output: Output | None = None

        # Keep the AppSession itself so background callers can find its current app without sharing a context.
        self._window_title_app_session = get_app_session()
        # The AppSession of a select() menu while it is displayed, so window titles can find its event loop.
        self._select_app_session: AppSession | None = None

        # Add functions decorated to be subcommands
        self._register_subcommands(self)

        ############################################################################################################
        # The following code block loads CommandSets, verifies command names, and registers subcommands.
        # This block should appear after all attributes have been created since the registration code
        # depends on them and it's possible a module's on_register() method may need to access some.
        ############################################################################################################
        # Load modular commands
        if command_sets:
            for command_set in command_sets:
                self.register_command_set(command_set)

        if auto_load_commands:
            self._autoload_commands()

        # Verify commands don't have invalid names (like starting with a shortcut)
        for cur_cmd in self.get_all_commands():
            valid, errmsg = self.statement_parser.is_valid_command(cur_cmd)
            if not valid:
                raise ValueError(f"Invalid command name '{cur_cmd}': {errmsg}")

        self.suggest_similar_command = suggest_similar_command
        self.default_suggestion_message = "Did you mean {}?"

        # the current command being executed
        self.current_command: Statement | None = None

        if mcp_port is not None:
            from . import _mcp_server

            self._mcp = _mcp_server.McpServer(self, port=mcp_port, name=mcp_name, leave_out=mcp_leave_out)

    def mcp_start(self) -> None:
        """Start the configured read-only MCP server when driving commands without cmdloop().

        Use [cmd2.Cmd.mcp_url][] or [cmd2.Cmd.mcp_status][] to check startup.
        """
        if self._mcp is None:
            raise ValueError("Configure mcp_port when constructing Cmd to enable the MCP server")
        self._mcp.mcp_start()

    def mcp_stop(self) -> None:
        """Stop this application's MCP server and release its listener. Safe to call repeatedly."""
        if self._mcp is not None:
            self._mcp.mcp_stop()

    @property
    def mcp_url(self) -> str | None:
        """Loopback URL of the running MCP server, or None if it is not serving."""
        return self._mcp.mcp_url if self._mcp is not None else None

    def mcp_status(self) -> list[str]:
        """Return human-readable lines describing the MCP listener and its latest snapshot."""
        return self._mcp.mcp_status() if self._mcp is not None else ["No MCP server: no port was configured"]

    def _should_continue_multiline(self) -> bool:
        """Return whether prompt-toolkit should continue prompting the user for a multiline command."""
        buffer: Buffer = get_app().current_buffer
        line: str = buffer.text

        used_macros = []

        # Continue until all macros are resolved
        while True:
            try:
                statement = self._check_statement_complete(line)
            except IncompleteStatement:
                # The statement (or the resolved macro) is incomplete.
                # Keep prompting the user.
                return True

            except (Cmd2ShlexError, EmptyStatement):
                # These are "finished" states (even if they are errors).
                # Submit so the main loop can handle the exception.
                return False

            # Check if this command matches a macro and wasn't already processed to avoid an infinite loop
            if statement.command in self.macros and statement.command not in used_macros:
                used_macros.append(statement.command)
                try:
                    line = self._resolve_macro(statement)
                except MacroError:
                    # Resolve failed. Submit to let the main loop handle the error.
                    return False
            else:
                # No macro found or already processed. The statement is complete.
                return False

    def _create_key_bindings(self, completekey: str) -> KeyBindings:
        """Create and configure custom key bindings for the PromptSession."""
        key_bindings = KeyBindings()

        # Take the place of prompt-toolkit's own binding for Tab, and do what it does. The difference is that
        # the request says it comes from this binding, which lets Cmd2Completer insert an opening quote and
        # start completion again. It can't tell from prompt-toolkit's request what kind of request it is.
        # A session which shows completions like readline has a different binding for Tab, which is left alone.
        @filters.Condition
        def menu_completion() -> bool:
            return self.active_session.complete_style != CompleteStyle.READLINE_LIKE

        # A filter keeps every filter it has been combined with, on its right, for as long as it lives. Those of
        # prompt-toolkit's own live as long as the process, and menu_completion refers to this application. It goes
        # first so that it is the one which keeps the other. The other way round, no application would ever be freed.
        @key_bindings.add(
            self.DEFAULT_COMPLETEKEY,
            filter=menu_completion & (filters.emacs_insert_mode | filters.vi_insert_mode),
        )
        def _complete_or_select_next(event: KeyPressEvent) -> None:  # pragma: no cover
            """Insert the common prefix of the completions, or select the next completion if a menu is open."""
            b = event.current_buffer
            if b.complete_state:
                b.complete_next()
            else:
                b.start_completion(insert_common_part=True, complete_event=_CompletionKeyEvent())

        # A custom completion key works alongside Tab, as it always has
        if completekey != self.DEFAULT_COMPLETEKEY:

            @key_bindings.add(completekey)
            def _trigger_completion(event: KeyPressEvent) -> None:  # pragma: no cover
                """Trigger completion using the custom completion key."""
                b = event.current_buffer
                if b.complete_state:
                    b.complete_next()
                else:
                    b.start_completion(select_first=False)

        @key_bindings.add("enter", filter=filters.completion_is_selected)
        def _accept_completion(event: KeyPressEvent) -> None:  # pragma: no cover
            """Accept a selected completion on Enter without submitting the command."""
            event.current_buffer.complete_state = None

        @key_bindings.add(Keys.BracketedPaste)
        def _handle_bracketed_paste(event: KeyPressEvent) -> None:
            """Handle bracketed paste by feeding lines as keystrokes separated by Enter.

            By default, prompt_toolkit inserts pasted text as a single buffer blob.
            Translating newlines into Enter keystrokes allows multiple pasted commands
            to execute sequentially and multiline commands to continue as expected.
            """
            data = event.data.replace("\r\n", "\n").replace("\r", "\n")
            if "\n" not in data:
                event.current_buffer.insert_text(data)
                return

            key_presses = []
            for i, line in enumerate(data.split("\n")):
                if i > 0:
                    key_presses.append(KeyPress(Keys.ControlM, "\r"))
                if line:
                    key_presses.append(KeyPress(Keys.Any, line))

            event.key_processor.feed_multiple(key_presses)

        return key_bindings

    def _create_main_session(
        self,
        *,
        auto_suggest: bool,
        complete_in_thread: bool,
        completekey: str,
        enable_rprompt: bool,
        refresh_interval: float,
    ) -> PromptSession[str]:
        """Create and return the main PromptSession for the application.

        Builds an interactive session if self.stdin and self.stdout are TTYs.
        Otherwise, uses dummy drivers to support non-interactive streams like
        pipes or files.
        """
        # Base configuration
        kwargs: dict[str, Any] = {
            "auto_suggest": AutoSuggestFromHistory() if auto_suggest else None,
            "bottom_toolbar": self.get_bottom_toolbar if self._bottom_toolbar_mode is not ToolbarMode.OFF else None,
            "color_depth": pt_resolve_color_depth(),
            "complete_style": CompleteStyle.MULTI_COLUMN,
            "complete_in_thread": complete_in_thread,
            "complete_while_typing": False,
            "completer": Cmd2Completer(self),
            "enable_suspend": True,
            "history": Cmd2History(item.raw for item in self.history),
            "key_bindings": self._create_key_bindings(completekey),
            "lexer": Cmd2Lexer(self),
            "multiline": filters.Condition(self._should_continue_multiline),
            "prompt_continuation": self.continuation_prompt,
            "refresh_interval": refresh_interval,
            "rprompt": self.get_rprompt if enable_rprompt else None,
            "style": DynamicStyle(get_pt_theme),
        }

        if self.stdin.isatty() and self.stdout.isatty():
            try:
                if self.stdin != sys.stdin:
                    kwargs["input"] = create_input(stdin=self.stdin)
                if self.stdout != sys.stdout:
                    kwargs["output"] = create_output(stdout=self.stdout)
                session: PromptSession[str] = PromptSession(**kwargs)
            except _TERMINAL_INIT_ERRORS:
                # Fallback to dummy input/output if PromptSession initialization fails.
                # This can happen in some CI environments (like GitHub Actions on Windows)
                # where isatty() is True but there is no real console.
                pass
            else:
                if sys.platform.startswith("win"):
                    join_surrogate_pairs(session.input)
                return session

        # Fallback to dummy drivers for non-interactive environments.
        kwargs.update(
            {
                "input": DummyInput(),
                "output": DummyOutput(),
            }
        )
        return PromptSession(**kwargs)

    @staticmethod
    def _hide_rprompt_when_done(session: PromptSession[str]) -> None:
        """Keep the right prompt out of the frame that is committed to the scrollback.

        prompt-toolkit ends every ``Application.run()`` with a final render, and that
        frame is what stays on the terminal. Its bottom toolbar container is filtered
        with ``~is_done`` so it is excluded, but the right prompt is a plain ``Float``
        with no such filter, which left a copy of the right prompt beside every
        accepted command line. This applies the same rule the toolbar already gets.

        The right prompt is cosmetic, so an upstream layout change must not stop the
        application from starting. If the float cannot be found, nothing happens and
        the previous behavior remains.

        :param session: the PromptSession whose right prompt should be hidden when done
        """
        for container in walk(session.layout.container):
            if not isinstance(container, FloatContainer):
                continue
            for float_ in container.floats:
                content = float_.content
                if isinstance(content, Window) and content.style == "class:rprompt":
                    float_.content = ConditionalContainer(content, filter=~filters.is_done)

    def find_commandsets(
        self, commandset_type: type[CommandSet[Any]], *, subclass_match: bool = False
    ) -> list[CommandSet[Any]]:
        """Find all CommandSets that match the provided CommandSet type.

        By default, locates a CommandSet that is an exact type match but may optionally return all CommandSets that
        are sub-classes of the provided type
        :param commandset_type: CommandSet sub-class type to search for
        :param subclass_match: If True, return all sub-classes of provided type, otherwise only search for exact match
        :return: Matching CommandSets
        """
        return [
            cmdset
            for cmdset in self._installed_command_sets
            if type(cmdset) == commandset_type or (subclass_match and isinstance(cmdset, commandset_type))  # noqa: E721
        ]

    def find_commandset_for_command(self, command_name: str) -> CommandSet[Any] | None:
        """Find the CommandSet that registered the command name.

        :param command_name: command name to search
        :return: CommandSet that provided the command
        """
        return self._cmd_to_command_sets.get(command_name)

    def _autoload_commands(self) -> None:
        """Load modular command definitions."""
        # Search for all subclasses of CommandSet, instantiate them if they weren't already provided in the constructor
        all_commandset_defs = CommandSet.__subclasses__()
        existing_commandset_types = [type(command_set) for command_set in self._installed_command_sets]

        def load_commandset_by_type(commandset_types: Sequence[type[CommandSet[Any]]]) -> None:
            for cmdset_type in commandset_types:
                # check if the type has sub-classes. We will only auto-load leaf class types.
                subclasses = cmdset_type.__subclasses__()
                if subclasses:
                    load_commandset_by_type(subclasses)
                else:
                    init_sig = inspect.signature(cmdset_type.__init__)
                    if not (
                        cmdset_type in existing_commandset_types
                        or len(init_sig.parameters) != 1
                        or "self" not in init_sig.parameters
                    ):
                        cmdset = cmdset_type()
                        self.register_command_set(cmdset)

        load_commandset_by_type(all_commandset_defs)

    def register_command_set(self, cmdset: CommandSet[Any]) -> None:
        """Installs a CommandSet, loading all commands defined in the CommandSet.

        :param cmdset: CommandSet to load
        """
        existing_commandset_types = [type(command_set) for command_set in self._installed_command_sets]
        if type(cmdset) in existing_commandset_types:
            raise CommandSetRegistrationError("CommandSet " + type(cmdset).__name__ + " is already installed")

        all_settables = self.settables
        if self.always_prefix_settables:
            if not cmdset.settable_prefix.strip():
                raise CommandSetRegistrationError("CommandSet settable prefix must not be empty")
            for key in cmdset.settables:
                prefixed_name = f"{cmdset.settable_prefix}.{key}"
                if prefixed_name in all_settables:
                    raise CommandSetRegistrationError(f"Duplicate settable: {key}")

        else:
            for key in cmdset.settables:
                if key in all_settables:
                    raise CommandSetRegistrationError(f"Duplicate settable {key} is already registered")

        cmdset.on_register(self)
        methods = cast(
            list[tuple[str, BoundCommandFunc[...]]],
            inspect.getmembers(
                cmdset,
                predicate=lambda meth: (  # type: ignore[arg-type]
                    isinstance(meth, Callable)  # type: ignore[arg-type]
                    and hasattr(meth, "__name__")
                    and meth.__name__.startswith(COMMAND_FUNC_PREFIX)
                ),
            ),
        )

        installed_attributes = []
        try:
            for cmd_func_name, command_method in methods:
                command = cmd_func_name[len(COMMAND_FUNC_PREFIX) :]

                self._install_command_function(cmd_func_name, command_method, type(cmdset).__name__)
                installed_attributes.append(cmd_func_name)

                completer_func_name = COMPLETER_FUNC_PREFIX + command
                cmd_completer = getattr(cmdset, completer_func_name, None)
                if cmd_completer is not None:
                    self._install_completer_function(command, cmd_completer)
                    installed_attributes.append(completer_func_name)

                help_func_name = HELP_FUNC_PREFIX + command
                cmd_help = getattr(cmdset, help_func_name, None)
                if cmd_help is not None:
                    self._install_help_function(command, cmd_help)
                    installed_attributes.append(help_func_name)

                self._cmd_to_command_sets[command] = cmdset

                # If this command is in a disabled category, then disable it
                command_category = self.get_command_category(command_method)
                if command_category in self.disabled_categories:
                    message_to_print = self.disabled_categories[command_category]
                    self.disable_command(command, message_to_print)

            self._installed_command_sets.add(cmdset)

            self._register_subcommands(cmdset)
            cmdset.on_registered()
        except Exception:
            cmdset.on_unregister()
            for attrib in installed_attributes:
                delattr(self, attrib)
            if cmdset in self._installed_command_sets:
                self._installed_command_sets.remove(cmdset)
            if cmdset in self._cmd_to_command_sets.values():
                self._cmd_to_command_sets = {key: val for key, val in self._cmd_to_command_sets.items() if val is not cmdset}
            cmdset.on_unregistered()
            raise

    def _build_parser(
        self,
        owner: CmdOrSet,
        parser_source: ParserSource[Any],
    ) -> Cmd2ArgumentParser:
        """Build argument parser for a command/subcommand.

        :param owner: the object that owns the command. If parser_source requires
                      a class argument (like a classmethod), this object's class is passed.
        :param parser_source: an existing Cmd2ArgumentParser instance or a factory
                              (callable, staticmethod, or classmethod) that returns one.
        :return: new parser
        :raises TypeError: if parser_source is an invalid type or if the factory fails
                           to return a Cmd2ArgumentParser
        """
        # Handle existing parser
        if isinstance(parser_source, argparse.ArgumentParser):
            if not isinstance(parser_source, Cmd2ArgumentParser):
                raise TypeError(
                    f"The parser must be an instance of 'Cmd2ArgumentParser' (or subclass). "
                    f"Received: '{type(parser_source).__name__}'."
                )
            return copy.deepcopy(parser_source)

        # Handle factories
        if isinstance(parser_source, staticmethod):
            parser = parser_source.__func__()
        elif isinstance(parser_source, classmethod):
            parser = parser_source.__func__(owner.__class__)
        else:
            # Following the ParserSource definition, any function with parameters
            # is assumed to be a one-argument factory expecting the owner's class.
            builder_sig = inspect.signature(parser_source)

            if builder_sig.parameters:
                parser = cast(Callable[[Any], Cmd2ArgumentParser], parser_source)(owner.__class__)
            else:
                parser = cast(Callable[[], Cmd2ArgumentParser], parser_source)()

        # Verify the factory returned the required type
        if not isinstance(parser, Cmd2ArgumentParser):
            builder_name = getattr(parser_source, "__name__", str(parser_source))
            raise TypeError(
                f"'{builder_name}' must return a 'Cmd2ArgumentParser' (or subclass). Received: '{type(parser).__name__}'."
            )

        return parser

    def _install_command_function(
        self, command_func_name: str, command_method: BoundCommandFunc[...], context: str = ""
    ) -> None:
        """Install a new command function into the CLI.

        :param command_func_name: name of command function to add
                                  This points to the command method and may differ from the method's
                                  name if it's being used as a synonym. (e.g. do_exit = do_quit)
        :param command_method: the actual command method which runs when the command function is called
        :param context: optional info to provide in error message. (e.g. class this function belongs to)
        :raises CommandSetRegistrationError: if the command function fails to install
        """
        # command_func_name must begin with COMMAND_FUNC_PREFIX to be identified as a command by cmd2.
        if not command_func_name.startswith(COMMAND_FUNC_PREFIX):
            raise CommandSetRegistrationError(f"{command_func_name} does not begin with '{COMMAND_FUNC_PREFIX}'")

        # command_method must start with COMMAND_FUNC_PREFIX for use in self.command_parsers.
        if not command_method.__name__.startswith(COMMAND_FUNC_PREFIX):
            raise CommandSetRegistrationError(f"{command_method.__name__} does not begin with '{COMMAND_FUNC_PREFIX}'")

        command = command_func_name[len(COMMAND_FUNC_PREFIX) :]

        # Make sure command function doesn't share name with existing attribute
        if hasattr(self, command_func_name):
            raise CommandSetRegistrationError(f"Attribute already exists: {command_func_name} ({context})")

        # Check if command has an invalid name
        valid, errmsg = self.statement_parser.is_valid_command(command)
        if not valid:
            raise CommandSetRegistrationError(f"Invalid command name '{command}': {errmsg}")

        # Check if command shares a name with an alias
        if command in self.aliases:
            self.pwarning(f"Deleting alias '{command}' because it shares its name with a new command")
            del self.aliases[command]

        # Check if command shares a name with a macro
        if command in self.macros:
            self.pwarning(f"Deleting macro '{command}' because it shares its name with a new command")
            del self.macros[command]

        setattr(self, command_func_name, command_method)

    def _install_completer_function(self, cmd_name: str, cmd_completer: BoundCompleter) -> None:
        completer_func_name = COMPLETER_FUNC_PREFIX + cmd_name

        if hasattr(self, completer_func_name):
            raise CommandSetRegistrationError(f"Attribute already exists: {completer_func_name}")
        setattr(self, completer_func_name, cmd_completer)

    def _install_help_function(self, cmd_name: str, cmd_help: Callable[..., None]) -> None:
        help_func_name = HELP_FUNC_PREFIX + cmd_name

        if hasattr(self, help_func_name):
            raise CommandSetRegistrationError(f"Attribute already exists: {help_func_name}")
        setattr(self, help_func_name, cmd_help)

    def unregister_command_set(self, cmdset: CommandSet[Any]) -> None:
        """Uninstalls a CommandSet and unloads all associated commands.

        :param cmdset: CommandSet to uninstall
        """
        if cmdset in self._installed_command_sets:
            self._check_uninstallable(cmdset)
            cmdset.on_unregister()
            self._unregister_subcommands(cmdset)

            methods: list[tuple[str, BoundCommandFunc[...]]] = cast(
                list[tuple[str, BoundCommandFunc[...]]],
                inspect.getmembers(
                    cmdset,
                    predicate=lambda meth: (  # type: ignore[arg-type]
                        isinstance(meth, Callable)  # type: ignore[arg-type]
                        and hasattr(meth, "__name__")
                        and meth.__name__.startswith(COMMAND_FUNC_PREFIX)
                    ),
                ),
            )

            for cmd_func_name, command_method in methods:
                command = cmd_func_name[len(COMMAND_FUNC_PREFIX) :]

                # Enable the command before uninstalling it to make sure we remove both
                # the real functions and the ones used by the DisabledCommand object.
                if command in self.disabled_commands:
                    self.enable_command(command)

                if command in self._cmd_to_command_sets:
                    del self._cmd_to_command_sets[command]

                # Only remove the parser if this is the actual
                # command since command synonyms don't own it.
                if cmd_func_name == command_method.__name__:
                    self.command_parsers.remove(command_method)

                if hasattr(self, COMPLETER_FUNC_PREFIX + command):
                    delattr(self, COMPLETER_FUNC_PREFIX + command)
                if hasattr(self, HELP_FUNC_PREFIX + command):
                    delattr(self, HELP_FUNC_PREFIX + command)

                delattr(self, cmd_func_name)

            cmdset.on_unregistered()
            self._installed_command_sets.remove(cmdset)

    def _check_uninstallable(self, cmdset: CommandSet[Any]) -> None:
        """Verify if a CommandSet can be safely uninstalled from the application.

        This method acts as a safety guard before unregistration. It inspects all
        command parsers provided by the CommandSet and recursively checks their
        subcommand hierarchies to ensure no other CommandSet or Cmd instance has
        attached subcommands to them.

        :param cmdset: the CommandSet instance to check for uninstallation safety
        :raises CommandSetRegistrationError: if it is not safe to uninstall the CommandSet
        """
        cmdset_id = id(cmdset)

        def check_parser_uninstallable(parser: Cmd2ArgumentParser) -> None:
            # Recursively verify no subcommands belong to a different CommandSet or Cmd instance
            try:
                subparsers_action = parser.get_subparsers_action()
            except ValueError:
                # No subcommands to check
                return

            # Prevent redundant traversal of parser aliases
            checked_parsers: set[Cmd2ArgumentParser] = set()

            for subparser in subparsers_action.choices.values():
                if subparser in checked_parsers:
                    continue
                checked_parsers.add(subparser)

                owner_id = getattr(subparser, constants.PARSER_ATTR_OWNER_ID, None)
                if owner_id is not None and owner_id != cmdset_id:
                    raise CommandSetRegistrationError(
                        f"Cannot uninstall CommandSet '{type(cmdset).__name__}' because it is still "
                        f"required by subcommand '{subparser.prog}'"
                    )
                check_parser_uninstallable(subparser)

        methods: list[tuple[str, BoundCommandFunc[...]]] = cast(
            list[tuple[str, BoundCommandFunc[...]]],
            inspect.getmembers(
                cmdset,
                predicate=lambda meth: (  # type: ignore[arg-type]
                    isinstance(meth, Callable)  # type: ignore[arg-type]
                    and hasattr(meth, "__name__")
                    and meth.__name__.startswith(COMMAND_FUNC_PREFIX)
                ),
            ),
        )

        for cmd_func_name, command_method in methods:
            # We only need to check if it's safe to remove the parser if this
            # is the actual command since command synonyms don't own it.
            if cmd_func_name == command_method.__name__:
                command_parser = self.command_parsers.get(command_method)
                if command_parser is not None:
                    check_parser_uninstallable(command_parser)

    def _register_subcommands(self, owner: CmdOrSet) -> None:
        """Register subcommands with their base command.

        :param owner: Cmd or CommandSet which owns the subcommand functions
        """
        if not (owner is self or owner in self._installed_command_sets):
            raise CommandSetRegistrationError("Cannot register subcommands with an unregistered CommandSet")

        # find methods that have the required attributes necessary to be recognized as a sub-command
        methods = inspect.getmembers(
            owner,
            predicate=lambda meth: (
                isinstance(meth, Callable)  # type: ignore[arg-type]
                and hasattr(meth, constants.SUBCOMMAND_ATTR_SPEC)
            ),
        )

        # iterate through all matching methods
        for _method_name, method in methods:
            spec: SubcommandSpec = getattr(method, constants.SUBCOMMAND_ATTR_SPEC)

            subcommand_valid, errmsg = self.statement_parser.is_valid_command(spec.name, is_subcommand=True)
            if not subcommand_valid:
                raise CommandSetRegistrationError(f"Subcommand {spec.name} is not valid: {errmsg}")

            # Create the subcommand parser and configure it
            subcmd_parser = self._build_parser(owner, spec.parser_source)
            if subcmd_parser.description is None and method.__doc__:
                subcmd_parser.description = strip_doc_annotations(method.__doc__)

            # Set the subcommand function
            defaults = {constants.NS_ATTR_SUBCOMMAND_FUNC: method}
            subcmd_parser.set_defaults(**defaults)

            # Record the ID of the instance that registered this subcommand parser
            setattr(subcmd_parser, constants.PARSER_ATTR_OWNER_ID, id(owner))

            # Attach this subcommand
            record = SubcommandRecord(
                name=spec.name,
                command=spec.command,
                help=spec.help,
                aliases=spec.aliases,
                deprecated=spec.deprecated,
                parser=subcmd_parser,
            )

            try:
                self.attach_subcommand(record)
            except ValueError as ex:
                raise CommandSetRegistrationError(str(ex)) from ex

    def _unregister_subcommands(self, owner: CmdOrSet) -> None:
        """Unregister subcommands from their base command.

        :param owner: Cmd or CommandSet which owns the subcommand functions
        """
        if not (owner is self or owner in self._installed_command_sets):
            raise CommandSetRegistrationError("Cannot unregister subcommands with an unregistered CommandSet")

        # find methods that have the required attributes necessary to be recognized as a sub-command
        methods = inspect.getmembers(
            owner,
            predicate=lambda meth: (
                isinstance(meth, Callable)  # type: ignore[arg-type]
                and hasattr(meth, constants.SUBCOMMAND_ATTR_SPEC)
            ),
        )

        # iterate through all matching methods
        for _method_name, method in methods:
            spec: SubcommandSpec = getattr(method, constants.SUBCOMMAND_ATTR_SPEC)

            with contextlib.suppress(ValueError):
                self.detach_subcommand(spec.command, spec.name)

    def get_root_parser_and_subcmd_path(self, command: str) -> tuple[Cmd2ArgumentParser, list[str]]:
        """Tokenize a command string and resolve the associated root parser and relative subcommand path.

        This helper handles the initial resolution of a command string (e.g., 'foo bar baz') by
        identifying 'foo' as the root command, retrieving its associated parser, and returning
        any remaining tokens (['bar', 'baz']) as a path relative to that parser for further traversal.

        :param command: full space-delimited command path leading to a parser (e.g. 'foo' or 'foo bar')
        :return: a tuple containing the Cmd2ArgumentParser for the root command and a list of
                 strings representing the relative path to the desired hosting parser.
        :raises ValueError: if the command is empty, the root command is not found, or
                            the root command does not use an argparse parser.
        """
        tokens = command.split()
        if not tokens:
            raise ValueError("Command path cannot be empty")

        root_command = tokens[0]
        subcommand_path = tokens[1:]

        # Search for the base command function and verify it has a parser defined
        command_func = self.get_command_func(root_command)
        if command_func is None:
            raise ValueError(f"Root command '{root_command}' does not exist")

        root_parser = self.command_parsers.get(command_func)
        if root_parser is None:
            raise ValueError(f"Command '{root_command}' does not use argparse")

        return root_parser, subcommand_path

    def attach_subcommand(self, record: SubcommandRecord) -> None:
        """Attach a parser as a subcommand to a command at the specified path.

        :param record: SubcommandRecord object describing the subcommand
        :raises TypeError: if record.parser is not an instance of Cmd2ArgumentParser (or subclass)
        :raises ValueError: if the command path is invalid, doesn't support subcommands, or the
                            subcommand already exists
        """
        root_parser, subcommand_path = self.get_root_parser_and_subcmd_path(record.command)
        root_parser.attach_subcommand(record, subcommand_path=subcommand_path)

    def detach_subcommand(self, command: str, subcommand: str) -> SubcommandRecord:
        """Detach a subcommand from a command at the specified path.

        :param command: full command path (space-delimited) leading to the parser hosting the
                        subcommand to be detached (e.g. 'foo bar')
        :param subcommand: name of the subcommand to detach
        :return: a SubcommandRecord object describing the detached subcommand
        :raises ValueError: if the command path is invalid or the subcommand doesn't exist
        """
        root_parser, subcommand_path = self.get_root_parser_and_subcmd_path(command)
        return root_parser.detach_subcommand(subcommand_path, subcommand)

    def detach_all_subcommands(self, command: str) -> list[SubcommandRecord]:
        """Detach all subcommands from a command at the specified path.

        :param command: full command path (space-delimited) leading to the parser hosting the
                        subcommands to be detached (e.g. 'foo bar')
        :return: a list of SubcommandRecord objects describing the detached subcommands
        :raises ValueError: if the command path is invalid or the command doesn't support subcommands
        """
        root_parser, subcommand_path = self.get_root_parser_and_subcmd_path(command)
        return root_parser.detach_all_subcommands(subcommand_path)

    @property
    def always_prefix_settables(self) -> bool:
        """Flags whether CommandSet settable values should always be prefixed.

        :return: True if CommandSet settable values will always be prefixed. False if not.
        """
        return self._always_prefix_settables

    @always_prefix_settables.setter
    def always_prefix_settables(self, value: bool) -> None:
        """Set whether CommandSet settable values should always be prefixed.

        :param value: True if CommandSet settable values should always be prefixed. False if not.
        :raises ValueError: If a registered CommandSet does not have a defined prefix
        """
        if not self._always_prefix_settables and value:
            for cmd_set in self._installed_command_sets:
                if not cmd_set.settable_prefix:
                    raise ValueError(
                        f"Cannot force settable prefixes. CommandSet {cmd_set.__class__.__name__} does "
                        f"not have a settable prefix defined."
                    )
        self._always_prefix_settables = value

    @property
    def settables(self) -> Mapping[str, Settable]:
        """Get all available user-settable attributes. This includes settables defined in installed CommandSets.

        :return: Mapping from attribute-name to Settable of all user-settable attributes from
        """
        all_settables = dict(self._settables)
        for cmd_set in self._installed_command_sets:
            cmdset_settables = cmd_set.settables
            for settable_name, settable in cmdset_settables.items():
                if self.always_prefix_settables:
                    all_settables[f"{cmd_set.settable_prefix}.{settable_name}"] = settable
                else:
                    all_settables[settable_name] = settable
        return all_settables

    def add_settable(self, settable: Settable) -> None:
        """Add a settable parameter to ``self.settables``.

        :param settable: Settable object being added
        """
        if not self.always_prefix_settables and settable.name in self.settables and settable.name not in self._settables:
            raise KeyError(f"Duplicate settable: {settable.name}")
        self._settables[settable.name] = settable

    def remove_settable(self, name: str) -> None:
        """Remove a settable parameter from ``self.settables``.

        :param name: name of the settable being removed
        :raises KeyError: if the Settable matches this name
        """
        try:
            del self._settables[name]
        except KeyError as exc:
            raise KeyError(name + " is not a settable parameter") from exc

    def build_settables(self) -> None:
        """Create the dictionary of user-settable parameters."""

        def get_allow_style_choices(_cli_self: Cmd) -> Choices:
            """Complete allow_style values."""
            styles = [val.name.lower() for val in ru.AllowStyle]
            return Choices.from_values(styles)

        def allow_style_type(value: str) -> ru.AllowStyle:
            """Convert a string value into an ru.AllowStyle."""
            try:
                return ru.AllowStyle[value.upper()]
            except KeyError as ex:
                raise ValueError(
                    f"must be {ru.AllowStyle.ALWAYS}, {ru.AllowStyle.NEVER}, or {ru.AllowStyle.TERMINAL} (case-insensitive)"
                ) from ex

        settable_description = Text.assemble(
            "Allow styled text in output (Options: ",
            (str(ru.AllowStyle.ALWAYS), Style(bold=True)),
            ", ",
            (str(ru.AllowStyle.NEVER), Style(bold=True)),
            ", ",
            (str(ru.AllowStyle.TERMINAL), Style(bold=True)),
            ")",
        )
        self.add_settable(
            Settable(
                "allow_style",
                allow_style_type,
                settable_description,
                self,
                choices_provider=get_allow_style_choices,
            )
        )
        self.add_settable(Settable("debug", bool, "Show full traceback on exception", self))
        self.add_settable(Settable("echo", bool, "Echo command issued into output", self))

        editor_description = Text.assemble(
            "Program used by ",
            ("'edit'", Style(bold=True)),
            " command",
        )
        self.add_settable(
            Settable(
                "editor",
                str,
                editor_description,
                self,
            )
        )

        self.add_settable(
            Settable(
                "max_completion_table_items",
                int,
                "Max results allowed to display a table",
                self,
            )
        )
        self.add_settable(
            Settable(
                "max_column_completion_results",
                int,
                "Max results to display in a single column",
                self,
            )
        )
        self.add_settable(Settable("quiet", bool, "Don't print nonessential feedback", self))
        self.add_settable(Settable("scripts_add_to_history", bool, "Scripts and pyscripts add commands to history", self))
        self.add_settable(Settable("timing", bool, "Report execution times", self))
        self.add_settable(Settable("traceback_show_locals", bool, "Display local variables in tracebacks", self))

        traceback_width_description = Text.assemble(
            "Maximum display width for tracebacks. Set to ",
            ("None", Style(bold=True)),
            " (case-insensitive) to fill entire terminal width.",
        )
        self.add_settable(
            Settable(
                "traceback_width",
                utils.optional_int,
                traceback_width_description,
                self,
            )
        )

    @property
    def bottom_toolbar_mode(self) -> ToolbarMode:
        """How the bottom toolbar is rendered.

        Read-only after construction: the reservation is established once for the lifetime of
        the command loop, so changing this while one is running would leave the terminal and
        the setting describing different things.

        :return: the mode this application was constructed with, or ``ToolbarMode.OFF`` if it was
            constructed with no lines for the toolbar
        """
        return self._bottom_toolbar_mode

    @property
    def bottom_toolbar_reserved_lines(self) -> int:
        """How many terminal rows reserved rendering keeps for the bottom toolbar.

        Read-only after construction, for the reason :attr:`bottom_toolbar_mode` is.

        :return: the number this application was constructed with, whether or not its toolbar is
            enabled and has them reserved
        """
        return self._bottom_toolbar_reserved_lines

    @property
    def allow_style(self) -> ru.AllowStyle:
        """Property needed to support do_set when it reads allow_style."""
        return ru.ALLOW_STYLE

    @allow_style.setter
    def allow_style(self, value: ru.AllowStyle) -> None:
        """Setter property needed to support do_set when it updates allow_style."""
        ru.ALLOW_STYLE = value
        self.main_session.color_depth = pt_resolve_color_depth()

    @property
    def traceback_show_locals(self) -> bool:
        """Property needed to support do_set when it reads traceback_show_locals."""
        if "show_locals" in self.traceback_kwargs:
            return cast(bool, self.traceback_kwargs["show_locals"])

        # If setting is not present, then return its default value.
        traceback_sig = inspect.signature(Traceback.__init__)
        show_locals = traceback_sig.parameters["show_locals"].default
        return cast(bool, show_locals)

    @traceback_show_locals.setter
    def traceback_show_locals(self, value: bool) -> None:
        """Setter property needed to support do_set when it updates traceback_show_locals."""
        self.traceback_kwargs["show_locals"] = value

    @property
    def traceback_width(self) -> int | None:
        """Property needed to support do_set when it reads traceback_width."""
        if "width" in self.traceback_kwargs:
            return cast(int | None, self.traceback_kwargs["width"])

        # If setting is not present, then return its default value.
        traceback_sig = inspect.signature(Traceback.__init__)
        width = traceback_sig.parameters["width"].default
        return cast(int | None, width)

    @traceback_width.setter
    def traceback_width(self, value: int | None) -> None:
        """Setter property needed to support do_set when it updates traceback_width."""
        self.traceback_kwargs["width"] = value

    @property
    def visible_prompt(self) -> str:
        """Read-only property to get the visible prompt with any ANSI style sequences stripped.

        Useful for test frameworks doing comparisons without having to worry about color/style.

        :return: the stripped prompt
        """
        return su.strip_style(self.prompt)

    def _get_core_print_console(
        self,
        *,
        file: IO[str],
        emoji: bool,
        markup: bool,
        highlight: bool,
    ) -> Cmd2BaseConsole:
        """Get a console configured for the specified stream and formatting settings.

        This method is intended for internal use by cmd2's core print methods.
        To avoid the overhead of repeated initialization, it manages a thread-local
        cache for consoles targeting ``self.stdout`` or ``sys.stderr``. It returns a cached
        instance if its configuration matches the request. For all other streams, or if
        the configuration has changed, a new console is created.

        Note: This implementation works around a bug in Rich where passing formatting settings
        (emoji, markup, and highlight) directly to console.print() or console.log() does not
        always work when printing certain Renderables. Passing them to the constructor instead
        ensures they are correctly propagated. Once this bug is fixed, these parameters can
        be removed from this method. For more details, see:
        https://github.com/Textualize/rich/issues/4028
        """
        # Dictionary of settings to check against cached consoles
        kwargs = {
            "emoji": emoji,
            "markup": markup,
            "highlight": highlight,
        }

        # Check if we should use or update a cached console
        if file is self.stdout:
            cached = self._console_cache.stdout
            if cached is not None and cached.matches_config(file=file, **kwargs):
                return cached

            # Create new console and update cache
            self._console_cache.stdout = Cmd2BaseConsole(file=file, **kwargs)
            return self._console_cache.stdout

        if file is sys.stderr:
            cached = self._console_cache.stderr
            if cached is not None and cached.matches_config(file=file, **kwargs):
                return cached

            # Create new console and update cache
            self._console_cache.stderr = Cmd2BaseConsole(file=file, **kwargs)
            return self._console_cache.stderr

        # For any other file, just create a new console
        return Cmd2BaseConsole(file=file, **kwargs)

    def print_to(
        self,
        file: IO[str],
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        style: StyleType | None = None,
        soft_wrap: bool = True,
        justify: JustifyMethod | None = None,
        emoji: bool = False,
        markup: bool = False,
        highlight: bool = False,
        rich_print_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Print objects to a given file stream.

        This method is configured for general-purpose printing. By default, it enables
        soft wrap and disables Rich's automatic detection for markup, emoji, and highlighting.
        These defaults can be overridden by passing explicit keyword arguments.

        :param file: file stream being written to
        :param objects: objects to print
        :param sep: string to write between printed text. Defaults to " ".
        :param end: string to write at end of printed text. Defaults to a newline.
        :param style: optional style to apply to output
        :param soft_wrap: Enable soft wrap mode. Defaults to True.
                          If True, text that doesn't fit will run on to the following line,
                          just like the built-in print() function. This is useful for raw text
                          and logs.
                          If False, Rich wraps text to fit the terminal width.
                          Set this to False when printing structured Renderables like
                          Tables, Panels, or Columns to ensure they render as expected.
                          For example, when soft_wrap is True, Panels truncate text
                          which is wider than the terminal.
        :param justify: justify method ("left", "center", "right", "full"). Defaults to None.
        :param emoji: If True, Rich will replace emoji codes (e.g., :smiley:) with their
                      corresponding Unicode characters. Defaults to False.
        :param markup: If True, Rich will interpret strings with tags (e.g., [bold]hello[/bold])
                       as styled output. Defaults to False.
        :param highlight: If True, Rich will automatically apply highlighting to elements within
                          strings, such as common Python data types like numbers, booleans, or None.
                          This is particularly useful when pretty printing objects like lists and
                          dictionaries to display them in color. Defaults to False.
        :param rich_print_kwargs: optional additional keyword arguments to pass to console.print().
        :param kwargs: Arbitrary keyword arguments. This allows subclasses to extend the signature of this
                       method and still call `super()` without encountering unexpected keyword argument errors.
                       These arguments are not passed to console.print().

        See the Rich documentation for more details on emoji codes, markup tags, and highlighting.
        """
        try:
            try:
                self._get_core_print_console(
                    file=file,
                    emoji=emoji,
                    markup=markup,
                    highlight=highlight,
                ).print(
                    *objects,
                    sep=sep,
                    end=end,
                    style=style,
                    justify=justify,
                    soft_wrap=soft_wrap,
                    **(rich_print_kwargs if rich_print_kwargs is not None else {}),
                )
            except BaseException:
                # A Rich console keeps what it could not write, or had not finished writing when a Ctrl-C arrived, and
                # writes it again before whatever is printed next.
                self._console_cache.clear()
                raise
        except BrokenPipeError:
            # This occurs if a command's output is being piped to another
            # process which closes the pipe before the command is finished
            # writing. If you would like your application to print a
            # warning message, then set the broken_pipe_warning attribute
            # to the message you want printed.
            if file != sys.stderr:
                self._print_broken_pipe_warning()

    def _print_broken_pipe_warning(self) -> None:
        """Print broken_pipe_warning, if there is one, to sys.stderr."""
        if self.broken_pipe_warning:
            # Should sys.stderr be a broken pipe too, print_to() says nothing about it
            self.print_to(sys.stderr, self.broken_pipe_warning)

    def _handle_console_broken_pipe(self, ex: ConsoleBrokenPipeError) -> None:
        """Handle a broken pipe which a cmd2 console raised while a command or one of its hooks was running.

        The print methods handle a broken pipe in print_to(). A command which prints through a cmd2 console
        of its own, as one which shows a Rich progress bar does, lets it escape. Call this while self.stdout
        is still what the command was writing to.

        :param ex: the exception the console raised
        :raises KeyboardInterrupt: if the broken pipe replaced one
        :raises SystemExit: if the broken pipe replaced one
        :raises ConsoleBrokenPipeError: if it was not the command's output which broke
        """
        # A console can hit the broken pipe while another exception is ending the command, as the with block
        # of a progress display exits for instance. Ctrl-C and exiting still mean what they did.
        context = ex.__context__
        while context is not None:
            if isinstance(context, (KeyboardInterrupt, SystemExit)):
                raise context
            context = context.__context__

        # Only the output of the command going away is expected. A console which was writing somewhere else,
        # to a socket for instance, has a failure to report.
        if not any(ex.file is stream for stream in (self.stdout, sys.stdout, sys.stderr)):
            raise ex

        if ex.file is not sys.stderr:
            self._print_broken_pipe_warning()

    def poutput(
        self,
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        style: StyleType | None = None,
        soft_wrap: bool = True,
        justify: JustifyMethod | None = None,
        emoji: bool = False,
        markup: bool = False,
        highlight: bool = False,
        rich_print_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Print objects to self.stdout.

        For details on the parameters, refer to the `print_to` method documentation.
        """
        self.print_to(
            self.stdout,
            *objects,
            sep=sep,
            end=end,
            style=style,
            soft_wrap=soft_wrap,
            justify=justify,
            emoji=emoji,
            markup=markup,
            highlight=highlight,
            rich_print_kwargs=rich_print_kwargs,
        )

    def perror(
        self,
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        style: StyleType | None = Cmd2Style.ERROR,
        soft_wrap: bool = True,
        justify: JustifyMethod | None = None,
        emoji: bool = False,
        markup: bool = False,
        highlight: bool = False,
        rich_print_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Print objects to sys.stderr.

        :param style: optional style to apply to output. Defaults to Cmd2Style.ERROR.

        For details on the other parameters, refer to the `print_to` method documentation.
        """
        self.print_to(
            sys.stderr,
            *objects,
            sep=sep,
            end=end,
            style=style,
            soft_wrap=soft_wrap,
            justify=justify,
            emoji=emoji,
            markup=markup,
            highlight=highlight,
            rich_print_kwargs=rich_print_kwargs,
        )

    def psuccess(
        self,
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        soft_wrap: bool = True,
        justify: JustifyMethod | None = None,
        emoji: bool = False,
        markup: bool = False,
        highlight: bool = False,
        rich_print_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Wrap poutput, but apply Cmd2Style.SUCCESS.

        For details on the parameters, refer to the `print_to` method documentation.
        """
        self.poutput(
            *objects,
            sep=sep,
            end=end,
            style=Cmd2Style.SUCCESS,
            soft_wrap=soft_wrap,
            justify=justify,
            emoji=emoji,
            markup=markup,
            highlight=highlight,
            rich_print_kwargs=rich_print_kwargs,
        )

    def pwarning(
        self,
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        soft_wrap: bool = True,
        justify: JustifyMethod | None = None,
        emoji: bool = False,
        markup: bool = False,
        highlight: bool = False,
        rich_print_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Wrap perror, but apply Cmd2Style.WARNING.

        For details on the parameters, refer to the `print_to` method documentation.
        """
        self.perror(
            *objects,
            sep=sep,
            end=end,
            style=Cmd2Style.WARNING,
            soft_wrap=soft_wrap,
            justify=justify,
            emoji=emoji,
            markup=markup,
            highlight=highlight,
            rich_print_kwargs=rich_print_kwargs,
        )

    def format_exception(self, exception: BaseException) -> str:
        """Format an exception for printing.

        If `debug` is true, a full traceback is included, if one exists.

        :param exception: the exception to be printed.
        :return: a formatted exception string
        """
        console = Cmd2ExceptionConsole(file=sys.stderr)
        with console.capture() as capture:
            # Only print a traceback if we're in debug mode and one exists.
            if self.debug and sys.exc_info() != (None, None, None):
                traceback = Traceback(**self.traceback_kwargs)
                console.print(traceback, end="")

            else:
                # Print the exception in the same style Rich uses after a traceback.
                exception_str = str(exception)

                if exception_str:
                    highlighter = ReprHighlighter()

                    final_msg = Text.assemble(
                        (f"{type(exception).__name__}: ", "traceback.exc_type"),
                        highlighter(exception_str),
                    )
                else:
                    final_msg = Text(f"{type(exception).__name__}", style="traceback.exc_type")

                # If not in debug mode and the 'debug' setting is available,
                # inform the user how to enable full tracebacks.
                if not self.debug and "debug" in self.settables:
                    help_msg = Text.assemble(
                        "\n\n",
                        ("To enable full traceback, run the following command: ", Cmd2Style.WARNING),
                        ("set debug true", Cmd2Style.COMMAND_LINE),
                    )
                    final_msg.append(help_msg)

                console.print(final_msg)

        return capture.get()

    def pexcept(
        self,
        exception: BaseException,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Print an exception to sys.stderr.

        If `debug` is true, a full traceback is also printed, if one exists.

        :param exception: the exception to be printed.
        :param kwargs: Arbitrary keyword arguments. This allows subclasses to extend the signature of this
                       method and still call `super()` without encountering unexpected keyword argument errors.
        """
        formatted_exception = self.format_exception(exception)
        self.print_to(sys.stderr, formatted_exception)

    def pfeedback(
        self,
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        style: StyleType | None = None,
        soft_wrap: bool = True,
        justify: JustifyMethod | None = None,
        emoji: bool = False,
        markup: bool = False,
        highlight: bool = False,
        rich_print_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Print nonessential feedback where the output can be silenced with the `quiet` setting.

        For details on the parameters, refer to the `print_to` method documentation.
        """
        if not self.quiet:
            self.poutput(
                *objects,
                sep=sep,
                end=end,
                style=style,
                soft_wrap=soft_wrap,
                justify=justify,
                emoji=emoji,
                markup=markup,
                highlight=highlight,
                rich_print_kwargs=rich_print_kwargs,
            )

    @staticmethod
    def _pager_failed_to_start(command: str, returncode: int) -> bool:
        """Return whether the shell could not run a pager at all, so that it showed nothing.

        A pager which did run has had the output, whatever status it exited with.

        :param command: the pager command given to the shell
        :param returncode: the status the shell exited with
        """
        if returncode == 0:
            return False
        if sys.platform.startswith("win"):
            # cmd.exe exits with 1 for a command it cannot find, which a pager may also do for
            # reasons of its own. Tell them apart by whether there is such a program.
            import shlex
            import shutil

            try:
                words = shlex.split(command, posix=False)
            except ValueError:
                return False
            return bool(words) and shutil.which(words[0].strip('"')) is None
        # What a POSIX shell exits with for a command it cannot find, or cannot execute.
        return returncode in (126, 127)

    def _beside_toolbar(self, stream: TextIO) -> TextIO:
        """Return the stream to write to for one which was self.stdout before.

        A toolbar which another thread has started since draws on that terminal, and wraps the stream. Text written to
        the wrapper goes above the toolbar.
        """
        # A ToolbarStream takes the place of a stream without being one to a type checker.
        current: object = self.stdout
        if isinstance(current, command_toolbar.ToolbarStream) and current.original is stream:
            return self.stdout
        return stream

    def _write_pager_output(self, output: str, stream: IO[str]) -> None:
        """Print captured pager output, escaping characters the terminal cannot encode."""
        try:
            stream.write(output)
        except UnicodeEncodeError:
            encoding = getattr(stream, "encoding", None) or "ascii"
            stream.write(output.encode(encoding, errors="backslashreplace").decode(encoding))
        stream.flush()

    def ppaged(
        self,
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        style: StyleType | None = None,
        chop: bool = False,
        soft_wrap: bool = True,
        justify: JustifyMethod | None = None,
        emoji: bool = False,
        markup: bool = False,
        highlight: bool = False,
        rich_print_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,  # noqa: ARG002
    ) -> None:
        """Print output using a pager.

        A pager is used when the terminal is interactive and may exit immediately if the output
        fits on the screen. On Windows, text with non-ASCII characters is printed directly when
        using ``more``, which can silently drop Unicode output. If the output stream rejects a
        character, it is shown as a backslash escape, in the built-in pager as well. A custom pager
        can still be used.
        A pager is not used inside a script (Python or text) or when output is
        redirected or piped, and in these cases, output is sent to `poutput`.

        The built-in pager is used where ``use_builtin_pager`` is True, which it is by default if
        the bottom toolbar is enabled, and on Windows. While the bottom toolbar is running, the
        built-in pager keeps it visible and refreshing. Otherwise the pager opens a display of its
        own on the terminal's alternate screen as needed, which leaves the screen as it was,
        including a line that earlier output left unfinished. Output that fits on the screen is
        written directly, preserving ``end``. Set ``use_builtin_pager=False`` to use the configured
        external ``pager`` or ``pager_chop`` command. External pagers temporarily hide the toolbar.

        The external pager is also used inside ``suspend_bottom_toolbar()``, while the main prompt,
        ``read_input()``, ``read_secret()`` or ``select()`` waits for input, and where prompt-toolkit
        uses a plain prompt for a dumb terminal. If the command toolbar fails to start, the pager
        leaves it disabled. If the pager cannot measure or start its own display, cmd2 reports the
        error once and skips that display for the rest of the session.

        If the toolbar stops after an error, the external pager is used for the rest of the command.
        If the built-in pager was open, the external pager receives the output already rendered for it.

        The built-in pager keeps the last column of each row free, so output is rendered for one
        column less than its window has. A ``width`` in ``rich_print_kwargs`` narrower than that
        is kept.

        If the external pager program cannot be run, for example because it is not installed, the
        output is printed without one. That pager command is not tried again while the application
        runs. The built-in pager is not affected.

        :param chop: True -> causes lines longer than the screen width to be chopped (truncated) rather than wrapped
                              - truncated text is still accessible by scrolling with the right & left arrow keys
                              - the built-in pager shows a ``>`` at the right edge of a line which has more to the right
                              - chopping is ideal for displaying wide tabular data as is done in utilities like pgcli
                     False -> causes lines longer than the screen width to wrap to the next line
                              - wrapping is ideal when you want to keep users from having to use horizontal scrolling
                     WARNING: The default external pager on Windows always wraps; the built-in pager supports chopping.
        :param soft_wrap: Enable soft wrap mode. If True, lines of text will not be word-wrapped or cropped to
                          fit the terminal width. Defaults to True.

                          Note: If chop is True and a pager is used, soft_wrap is automatically set to True to
                          prevent wrapping and allow for horizontal scrolling.

        For details on the other parameters, refer to the `print_to` method documentation.
        """
        # Another thread can redirect self.stdout while the output is rendered. The external pager and the writes
        # below still send the output to the stream it was meant for.
        stdout = self.stdout

        # Detect if we are running within an interactive terminal.
        # Don't try to use the pager when being run by a continuous integration system like Jenkins + pexpect.
        functional_terminal = (
            self.stdin.isatty() and stdout.isatty() and (sys.platform.startswith("win") or os.environ.get("TERM") is not None)
        )

        # A pager application blocks, so only run one if not redirecting or running a script (either text or Python).
        can_block = not (self._redirecting or self.in_pyscript() or self.in_script())

        pager = self.pager_chop if chop else self.pager

        # Share the command toolbar's display when it is running, or that of a pager which another thread has open.
        # Otherwise the pager may need its own.
        toolbar = self._command_toolbar
        builtin_pager = None
        columns = None
        if self.use_builtin_pager and functional_terminal and can_block:
            # The thread which draws a display cannot wait for itself to show a pager there
            if toolbar is not None and toolbar.is_active and not command_toolbar.on_display_thread():
                builtin_pager = toolbar
                columns = toolbar.pager_columns()
            elif self._can_start_pager_display():
                try:
                    display = command_toolbar.CommandToolbar(self, stream=stdout)
                    columns = display.pager_columns()
                except Exception as exc:  # noqa: BLE001
                    self._disable_pager_display(exc)
                else:
                    builtin_pager = display

        # Check if we are outputting to a pager. An external one which the shell could not run is not tried again,
        # which is no reason to go without the built-in pager.
        if functional_terminal and can_block and (builtin_pager is not None or pager not in self._unrunnable_pagers):
            # Chopping overrides soft_wrap, but only for what the pager is given
            pager_soft_wrap = soft_wrap or chop

            print_kwargs = dict(rich_print_kwargs) if rich_print_kwargs is not None else {}
            if columns is not None:
                # The built-in pager shows fewer columns of a line on a row than the terminal has. Whatever Rich
                # makes as wide as it is given room for, such as a table, has to be given that much room.
                width = print_kwargs.get("width")
                print_kwargs["width"] = columns if width is None else min(width, columns)

            # Generate the bytes to send to the pager
            console = self._get_core_print_console(
                file=stdout,
                emoji=emoji,
                markup=markup,
                highlight=highlight,
            )
            with console.capture() as capture:
                console.print(
                    *objects,
                    sep=sep,
                    end=end,
                    style=style,
                    justify=justify,
                    soft_wrap=pager_soft_wrap,
                    **print_kwargs,
                )
            output = capture.get()

            if builtin_pager is not None:
                if builtin_pager is toolbar:
                    if builtin_pager.page(output, chop=chop, stream=stdout):
                        return
                    self._note_pager_failure(builtin_pager)
                elif self._page_on_own_display(builtin_pager, output, chop=chop):
                    return
            # Either the built-in pager is not used, or its display could not start, or stopped after an error while
            # the pager was open, and the pager with it. A command whose toolbar stopped carries on without one, so
            # its output is paged with the external pager. It is not rendered again for that: what it was rendered
            # from may not give it twice.

            if console.legacy_windows:
                # A legacy Windows console prints ANSI style sequences as text when an external pager writes them.
                output = su.strip_style(output)

            windows_more = sys.platform.startswith("win") and pager.casefold() in {"more", "more.com"}
            if (windows_more and not output.isascii()) or pager in self._unrunnable_pagers:
                # Windows more can silently drop Unicode text while returning exit code 0. A pager which could not
                # be run is only got this far with by the built-in pager giving way, and is not tried again.
                self._write_pager_output(output, self._beside_toolbar(stdout))
                return

            # As for a pipe: the pager gets UTF-8, and on Windows the console is UTF-8 while it runs.
            output_bytes = output.encode("utf-8", "replace")

            # Prevent KeyboardInterrupts while in the pager. The pager application will
            # still receive the SIGINT since it is in the same process group as us.
            with self.suspend_bottom_toolbar(), self.sigint_protection, utils._utf8_console():
                import subprocess

                pipe_proc = subprocess.Popen(  # noqa: S602
                    pager,
                    shell=True,
                    stdin=subprocess.PIPE,
                    stdout=stdout,
                )
                pipe_proc.communicate(output_bytes)

                # If the pager was killed (e.g. SIGKILL), the terminal might be in a bad state.
                # Attempt to restore terminal settings and foreground process group.
                if not sys.platform.startswith("win") and self._initial_termios_settings is not None and self.stdin.isatty():
                    try:
                        import termios

                        # Ensure we are in the foreground process group, without being stopped with SIGTTOU for asking from the
                        # background
                        if hasattr(os, "tcsetpgrp") and hasattr(os, "getpgrp"):
                            utils.ProcReader._set_foreground_group(self.stdin.fileno(), os.getpgrp())

                        # Restore terminal attributes
                        if self._initial_termios_settings is not None:
                            termios.tcsetattr(self.stdin.fileno(), termios.TCSANOW, self._initial_termios_settings)

                    except (OSError, termios.error):
                        pass

            if not self._pager_failed_to_start(pager, pipe_proc.returncode):
                return

            # The shell has said why there is no pager. Remember that, so it is not asked every time.
            self._unrunnable_pagers.add(pager)
            if builtin_pager is not None:
                # The built-in pager gave way to a pager which has shown nothing. What it was showing is not
                # rendered again for that either.
                self._write_pager_output(output, self._beside_toolbar(stdout))
                return
            # Nothing has been shown, so this once the objects are rendered a second time below.

        # Nothing is paging the output, so print it with poutput(), which an application can override. If another thread
        # has redirected self.stdout since, the output still goes to the stream it was meant for.
        unpaged_kwargs: dict[str, Any] = {
            "sep": sep,
            "end": end,
            "style": style,
            "soft_wrap": soft_wrap,
            "justify": justify,
            "emoji": emoji,
            "markup": markup,
            "highlight": highlight,
            "rich_print_kwargs": rich_print_kwargs,
        }
        if self.stdout is self._beside_toolbar(stdout):
            self.poutput(*objects, **unpaged_kwargs)
        else:
            self.print_to(stdout, *objects, **unpaged_kwargs)

    def ppretty(
        self,
        obj: Any,
        *,
        file: IO[str] | None = None,
        indent_size: int = 4,
        indent_guides: bool = True,
        max_length: int | None = None,
        max_string: int | None = None,
        max_depth: int | None = None,
        expand_all: bool = False,
        end: str = "\n",
    ) -> None:
        """Pretty print an object.

        This is a cmd2-compatible replacement for rich.pretty.pprint().

        :param obj: object to pretty print
        :param file: file stream being written to or None for self.stdout.
                     Defaults to None.
        :param indent_size: number of spaces in indent. Defaults to 4.
        :param indent_guides: enable indentation guides. Defaults to True.
        :param max_length: maximum length of containers before abbreviating, or None for no abbreviation.
                           Defaults to None.
        :param max_string: maximum length of strings before truncating, or None to disable. Defaults to None.
        :param max_depth: maximum depth for nested data structures, or None for unlimited depth. Defaults to None.
        :param expand_all: Expand all containers. Defaults to False.
        :param end: string to write at end of printed text. Defaults to a newline.
        """
        # The overflow and soft_wrap values match those in rich.pretty.pprint().
        # This ensures long strings are neither truncated with ellipses nor broken
        # up by injected newlines.
        pretty_obj = Pretty(
            obj,
            indent_size=indent_size,
            indent_guides=indent_guides,
            max_length=max_length,
            max_string=max_string,
            max_depth=max_depth,
            expand_all=expand_all,
            overflow="ignore",
        )

        self.print_to(
            file or self.stdout,
            pretty_obj,
            soft_wrap=True,
            end=end,
        )

    def get_bottom_toolbar(self) -> AnyFormattedText:
        """Get the bottom toolbar content.

        This method is called by prompt-toolkit at the main prompt and during commands if ``bottom_toolbar_mode``
        was set to a mode other than ``ToolbarMode.OFF`` during initialization. Because prompt-toolkit executes this callback
        on every UI refresh (such as on every keypress or at scheduled refresh intervals), keeping
        this function highly optimized is critical to ensuring the CLI remains responsive.

        Override this if you want a bottom toolbar displaying contextual information useful for
        your application. This could be information like the application name, current state,
        or even a real-time clock.

        Reserved rendering uses as many rows as ``bottom_toolbar_reserved_lines`` says, whatever
        this returns. Each line of the content goes on a row of its own, and is clipped without
        wrapping. An ellipsis in the rightmost column indicates omitted text, or on the last row
        omitted lines. Widths are measured in terminal columns; wide characters are never split.

        During command execution this callback runs in a background UI thread. Protect shared
        state with a lock when necessary, but never hold that lock in a command while it prompts
        for input, pages output, runs a shell command, or otherwise pauses the toolbar: pausing
        waits up to ten seconds for this callback to return, and then fails the command. The
        built-in pager shares this toolbar. It is suspended while another prompt, external pager,
        or interactive shell owns the terminal.

        Do not run commands from this callback, such as through ``PyBridge`` or ``onecmd_plus_hooks()``.
        During a command, the two would share the application's state, such as ``self.stdout``, which
        a command run through ``PyBridge`` replaces while it runs. Output which the other command writes
        in that time is lost.

        If this callback raises an exception during a command, the error is reported once and the
        command carries on without the toolbar. With reserved rendering the toolbar keeps its last
        content instead, at the prompt too, until this callback works again.

        :return: Content to populate the bottom toolbar.
        """
        return None

    def _require_terminal_ownership(self) -> None:
        """Refuse to use the terminal while a display that would not stop still holds it.

        A display that timed out on shutdown is disabled for the rest of the session, but that
        only stops another one from starting. Its thread is still inside the application:
        rendering, and reading the same input. Handing that terminal to a guest, or prompting
        on it, would put two readers on one device and interleave their output.

        The check heals itself. The thread may finish late -- a render callback that finally
        returned, a subprocess that finally exited -- and once it has, the terminal is ours
        again and this stops refusing.

        :raises _DisplayStillRunningError: while the surviving display still holds the terminal
        """
        display = self._display_holding_terminal
        if display is None:
            return
        if display.complete_abandoned_shutdown():
            # Its thread has ended, so the teardown its timed-out pause could not do has been
            # finished here. Clearing the reference without that would hand the next prompt an
            # application still dressed as the command display.
            self._display_holding_terminal = None
            return
        raise command_toolbar._DisplayStillRunningError("the bottom toolbar's display has not released the terminal")

    def _await_terminal_ownership(self) -> bool:
        """Wait for a display that would not stop to release the terminal before the main prompt.

        Prompting while its thread is still inside the application would put two readers on one
        terminal, so the command loop waits rather than failing. The thread usually finishes once
        its toolbar callback returns. If it never does, Ctrl-C gives up on it and ends the loop.

        :return: whether the terminal is ours to prompt on
        """
        display = self._display_holding_terminal
        if display is None:
            return True
        try:
            # The display left the terminal in raw mode, where Ctrl-C is only a key, and the binding
            # that would signal it runs on the event loop the stuck callback is blocking. Cook the
            # terminal so its driver sends SIGINT again. This is not undone: a display that finishes
            # restores the modes it found, and one given up on should leave the terminal cooked.
            # From here on Ctrl-C can arrive at any point, including while the notice is printing.
            self.main_session.app.input.cooked_mode().__enter__()
            self.perror("Waiting for the bottom toolbar to release the terminal. Press Ctrl-C to quit.")
            while display.thread_is_alive:
                time.sleep(0.05)
        except KeyboardInterrupt:
            return False
        self._require_terminal_ownership()
        return True

    @contextlib.contextmanager
    def suspend_bottom_toolbar(self) -> Generator[None]:
        """Temporarily hide the command toolbar and give exclusive access to the terminal.

        Use this context manager around application-specific calls to ``input()``, other
        terminal UIs, or subprocesses that inherit the terminal. cmd2 automatically suspends
        its toolbar for external pagers and shell commands. Managed input prompts borrow
        the reservation without releasing the rows.

        In reserved mode this also gives the reserved rows back, because a program that
        inherits the terminal knows nothing about a scroll region and would find its output
        confined to rows it never asked for. The rows are taken again afterwards.

        If the built-in pager is open on another thread, in the toolbar or in a display of its
        own, entering this context closes it and waits for the terminal to be restored. The
        pager prints any text it has yet to show before handing over the terminal and stays
        closed on exit. Until all suspensions end, including those of other threads, the
        toolbar stays hidden and ``ppaged()`` uses the external pager.

        On the thread which draws the toolbar, as in ``get_bottom_toolbar()`` or in a stream which
        prompt-toolkit draws it on, this context hides nothing. Hiding the toolbar waits for that
        thread to stop.
        """
        with self._quiesce_bottom_toolbar():
            # A display's own thread has paused nothing, so the rows still belong to the toolbar there.
            reserved = None if command_toolbar.on_display_thread() else self._reserved_toolbar

            if reserved is None:
                yield
                return

            # Inside the pause, not around it: the renderer has to be quiet before the
            # margins go, or a frame could land in rows that are no longer reserved.
            #
            # Handing the rows over and taking them back are done under protection. A Ctrl-C which cut either short
            # could leave the terminal's lock held, which the display's thread waits for, or the rows with no owner.
            lent = contextlib.ExitStack()

            def take_back() -> None:
                # Told of an error which ends the block, a failure to take the rows back does not replace it
                lent.__exit__(*sys.exc_info())

            finish = self._display_protection.finishing(take_back)
            with finish, finish:
                with self._display_protection:
                    lent.enter_context(reserved.suspended())
                yield

    @contextlib.contextmanager
    def _quiesce_bottom_toolbar(self) -> Generator[None]:
        """Stop the command display without giving the terminal away.

        This is the other half of the distinction the reserved row makes necessary. Pausing
        the renderer and the input reader is one thing; handing the physical terminal to
        something else is another, and the ordinary end of a command needs only the first --
        the toolbar has to still be there when the next prompt appears.
        """
        on_display_thread = command_toolbar.on_display_thread()
        if not on_display_thread:
            self._require_terminal_ownership()
        # Secondary prompts use this context too. They share the main prompt's terminal, but run
        # their own applications, so the main application's is_running flag cannot detect them.
        with self._suspend_pager_display():
            # Only one display runs at a time, so on a display's own thread the toolbar is that display.
            toolbar = None if on_display_thread else self._command_toolbar
            with toolbar.suspend() if toolbar is not None else contextlib.nullcontext():
                yield

    @property
    def reserved_toolbar(self) -> "ReservedToolbar | None":
        """The reserved-row toolbar owning the terminal, or ``None`` in legacy mode."""
        return self._reserved_toolbar

    def _show_toolbar_message(self, message: str) -> None:
        """Show what is to be known about the reserved toolbar, where it does not go into the middle of a prompt.

        :param message: an error which the application carries on after
        """
        if self._command_toolbar is not None and self._command_toolbar.is_active:
            self.perror(message)
        else:
            # Above the main prompt, or the next one
            self.add_alert(msg=Text(message, style=Cmd2Style.ERROR))

    @contextlib.contextmanager
    def _reserved_toolbar_context(self) -> Generator[None]:
        """Own the reserved-row toolbar for the lifetime of one command loop.

        The mode is chosen here rather than at construction because the answer depends on the
        session in use *now*: a caller may have replaced ``main_session`` since, and the
        terminal it renders to is what decides whether a reservation is possible.

        A refused reservation is not a refused loop. A terminal which would be left with fewer
        than two rows for everything else has none reserved, and the toolbar renders natively,
        which is why the object is kept even when it is inactive -- the terminal can grow back.
        """
        mode, _reason = select_toolbar_mode(
            self._bottom_toolbar_mode,
            self.main_session.app.output,
            toolbar_enabled=self.main_session.bottom_toolbar is not None,
            interactive=self._is_tty_session(self.main_session),
            layout_supported=native_toolbar_container(self.main_session) is not None,
        )
        if mode is not ToolbarMode.RESERVED:
            yield
            return

        toolbar = ReservedToolbar(
            self.main_session,
            lambda: self.main_session.bottom_toolbar,
            reserved_rows=self._bottom_toolbar_reserved_lines,
        )
        toolbar.message_handler = self._show_toolbar_message

        def stop() -> None:
            try:
                toolbar.stop()
            finally:
                self._reserved_toolbar = None

        # Stopped under protection. A Ctrl-C which cut that short could leave the shell with a scroll region.
        finish = self._display_protection.finishing(stop)
        with finish, finish:
            # Another thread can have a pager open in a display of its own, which has borrowed the application
            # that the reservation is bound to. No other can start once there is a reservation.
            with self._suspend_pager_display():
                self._reserved_toolbar = toolbar
                toolbar.start()
            yield

    def _begin_prompt_above_reserved_rows(self, reserved: ReservedToolbar) -> bool:
        """Have the terminal ready for a prompt, and tell whether it is drawn above reserved rows.

        A Ctrl-C which cut this short could leave the terminal's lock held, which the thread of the next
        command's display waits for, or the rows not reserved. This calls nothing of the application's which could
        take long, so none is needed.
        """
        with self._display_protection:
            return reserved.begin_prompt()

    @contextlib.contextmanager
    def _suspend_pager_display(self, *, close: bool = True) -> Generator[None]:
        """Keep temporary displays off the terminal without hiding a persistent command toolbar.

        :param close: False to leave one alone which is running already, and only let no other start
        """
        if command_toolbar.on_display_thread():
            # A display's callbacks, such as get_bottom_toolbar(), run on its own thread, which has to keep running for
            # the display to finish starting or to close. Waiting for either here would never end. No other display can
            # start while this one runs.
            yield
            return
        # A Ctrl-C can arrive at any statement which signal protection does not cover. The suspension is counted inside
        # the block which takes it off the count, and both are done under protection. One left on the count would keep
        # the toolbar and the pager's own display from starting for as long as the application runs.
        thread = threading.get_ident()
        counted = False

        def take_off_the_count() -> None:
            if counted:
                with self._pager_lock:
                    self._toolbar_suspensions.remove(thread)
                    self._pager_condition.notify_all()

        finish = self._display_protection.finishing(take_off_the_count)
        with finish, finish:
            with self._display_protection, self._pager_lock:
                self._toolbar_suspensions.append(thread)
                counted = True
            with self._pager_lock:
                # A thread holding either reservation can get here through a stream it writes to. It must wait for
                # neither: not for itself, nor for a thread starting the command toolbar, which waits for this thread's
                # display to close. Such a thread writes only while its display is not running, and no other display
                # can start until it gives its reservation up.
                if thread not in (self._pager_display_owner, self._command_toolbar_starting):
                    self._pager_condition.wait_for(lambda: self._command_toolbar_starting is None)
                    if close:
                        self._close_pager_display()
                    else:
                        # One which is starting replaces the streams, as whoever calls this is about to
                        self._pager_condition.wait_for(
                            lambda: self._pager_display is None or self._pager_display is self._command_toolbar
                        )
            yield

    def _replace_stream(self, obj: Any, name: str, stream: Any) -> None:
        """Replace a stream, or restore one which was replaced, while a display can stop on another thread.

        A display has streams of its own in place while it runs, and may have stopped since one of them was replaced.
        """
        with self._pager_lock:
            setattr(obj, name, command_toolbar.without_stopped_display(stream))

    def _close_pager_display(self) -> None:
        """With the lock held, ask a temporary display's owner to restore the application and streams."""
        if self._pager_display is not None:
            self._pager_display.pager_close_requested.set()
            self._pager_condition.wait_for(lambda: self._pager_display is None)

    def _can_start_pager_display(self) -> bool:
        """Whether the built-in pager can borrow the main prompt's terminal for a display of its own.

        It cannot while the command loop has rows reserved for the toolbar. Its toolbar shows the pager then. Where that
        is not running, such as between commands, the external pager is lent the whole terminal and gives the rows back.
        """
        return (
            self._command_toolbar is None
            and (self._reserved_toolbar is None or self._reserved_toolbar.bridge is None)
            and self._command_toolbar_starting is None
            and self._pager_display is None
            and not self._toolbar_suspensions
            and not self._redirecting
            and not self._command_toolbar_disabled
            and not self._pager_display_disabled
            and not self._pager_failure.in_command
            and self._is_tty_session(self.main_session)
            and not self._is_dumb_terminal_session(self.main_session)
            and not self.main_session.app.is_running
        )

    def _disable_pager_display(self, error: BaseException) -> None:
        """Say once why the built-in pager has no display of its own, and do not try to give it one again."""
        self._pager_display_disabled = True
        self.perror(f"Using the external pager, since the built-in pager could not start: {error!r}")

    def _page_on_own_display(self, display: command_toolbar.CommandToolbar, text: str, *, chop: bool) -> bool:
        """Show text in the built-in pager on a display which is started for it, and stopped when the pager closes.

        :param display: a display which has not been started, and which writes directly to the stream the text is for
        :param text: what to show, rendered for a terminal of as many columns as display.pager_columns() returns
        :param chop: True to cut lines off at the edge of the screen, False to wrap them
        :return: False if the display could not start, or the text was not shown for a reason which
                 CommandToolbar.page() gives; True otherwise
        """

        def give_up_reservation() -> None:
            with self._pager_lock:
                if self._pager_display is display:
                    self._note_pager_failure(display)
                    if self._command_toolbar is display:
                        self._command_toolbar = None
                    self._pager_display = None
                    self._pager_display_owner = None
                    self._pager_condition.notify_all()

        # A Ctrl-C can arrive at any statement which signal protection does not cover. The reservation is made inside the
        # block which gives it up, and given up under protection. One left held would keep the next prompt waiting for it.
        finish = self._display_protection.finishing(give_up_reservation)
        with finish, finish:
            # A prompt may have taken the terminal while Rich rendered the output. Reserve it before
            # starting the UI thread, without holding the lock while waiting for a render.
            with self._pager_lock:
                # Another command may have redirected its output meanwhile, or the application replaced self.stdout.
                if not self._can_start_pager_display() or self.stdout is not display.stream:
                    return False
                self._pager_display = display
                self._pager_display_owner = threading.get_ident()
            if self._run_pager_display(display, text, chop=chop):
                return True
            if display.pager_close_requested.is_set():
                # The next reader is waiting. Deliver the text before releasing the terminal,
                # since an external pager would compete with that reader for keystrokes.
                display.write_output(text)
                return True
            return False

    def _note_pager_failure(self, display: command_toolbar.CommandToolbar) -> None:
        """Have the rest of the current thread's command use the external pager if this display failed."""
        if display.failed and self._pager_failure.in_command is not None:
            self._pager_failure.in_command = True

    def _run_pager_display(self, display: command_toolbar.CommandToolbar, text: str, *, chop: bool) -> bool:
        """Use the reserved terminal and restore it before falling back to another output method."""
        # Output which fits is written directly, since a display would take the whole screen for it. It leaves room for
        # the toolbar to take as many rows as it did when it was last drawn.
        size = display.pager_size()
        if size is None:
            return False
        if display.write_if_fits(text, size, chop=chop, toolbar_height=display.toolbar_rows_to_leave()):
            return True

        started = False

        def stop() -> None:
            if started:
                display.stop()

        # The display starts inside the block which stops it, so that a Ctrl-C which arrives as the protection it started
        # under ends finds it stopped too. It would keep the terminal otherwise.
        finish = self._display_protection.finishing(stop)
        with finish, finish:
            with self._display_protection:
                try:
                    display.start()
                except Exception as exc:  # noqa: BLE001
                    self._disable_pager_display(exc)
                    return False
                started = True
                with self._pager_lock:
                    self._command_toolbar = display
                    self._pager_condition.notify_all()
            return display.page(text, chop=chop)

    def _start_command_toolbar(self) -> command_toolbar.CommandToolbar | None:
        """Reserve the main application before starting the command toolbar's input reader."""
        toolbar: command_toolbar.CommandToolbar | None = None
        error: Exception | None = None
        reserved = False

        def give_up_reservation() -> None:
            nonlocal reserved
            if reserved:
                with self._pager_lock:
                    self._command_toolbar_starting = None
                    self._pager_condition.notify_all()
                reserved = False

        # A Ctrl-C can arrive at any statement which signal protection does not cover, and it ends the command loop.
        # The reservation is made under protection, as the toolbar is started and the reservation given up. Whatever a
        # Ctrl-C finds done is undone before it goes on. A toolbar left running would keep the terminal, and a
        # reservation left held would keep the toolbar and the pager's own display from starting again.
        try:
            if (
                self._command_toolbar_disabled
                or self.main_session.bottom_toolbar is None
                or not self._is_tty_session(self.main_session)
                or self._is_dumb_terminal_session(self.main_session)
            ):
                return None
            with self._display_protection, self._pager_lock:
                # Another thread which captures or redirects the output of a command is usually done with it at once, and the
                # command which starts would go without its toolbar for as long as it takes.
                thread = threading.get_ident()
                self._pager_condition.wait_for(
                    lambda: all(other == thread for other in self._toolbar_suspensions), timeout=0.1
                )
                if (
                    self._command_toolbar_starting is not None
                    or (self._command_toolbar is not None and self._command_toolbar is not self._pager_display)
                    or self._toolbar_suspensions
                ):
                    return None
                self._command_toolbar_starting = threading.get_ident()
                reserved = True
            with self._pager_lock:
                self._close_pager_display()
            with self._display_protection:
                try:
                    starting = command_toolbar.CommandToolbar(self)
                    starting.start()
                    toolbar = self._command_toolbar = starting
                except Exception as exc:  # noqa: BLE001
                    error = exc
                give_up_reservation()
        except BaseException:
            with self._display_protection:
                give_up_reservation()
                if toolbar is not None:
                    self._stop_command_toolbar(toolbar)
            raise
        if error is not None:
            # The toolbar is cosmetic, so a display that cannot start must not take
            # the command down, nor escape cmdloop() and leave its signal handlers
            # installed. Report it once and run without it for the rest of the session.
            self._command_toolbar_disabled = True
            self.perror(f"Disabling the bottom toolbar during commands: {error!r}")
            return None
        return toolbar

    def _stop_command_toolbar(self, toolbar: command_toolbar.CommandToolbar) -> None:
        """Stop the toolbar which _start_command_toolbar() started."""
        with self._display_protection:
            try:
                toolbar.stop()
            except command_toolbar._DisplayStillRunningError as exc:
                # The display has already disabled itself and kept hold of the terminal,
                # which the next prompt waits for. Like a display that cannot start, it
                # must not escape cmdloop() over a toolbar callback that will not return.
                self._report_stuck_display(exc)
            finally:
                # Always forget a toolbar that has been torn down. Keeping a failed
                # one would disable the toolbar for the rest of the session.
                self._command_toolbar = None

    def _report_stuck_display(self, error: command_toolbar._DisplayStillRunningError) -> None:
        """Say once that commands go on without a toolbar, however many times its display was asked to stop."""
        if not self._stuck_display_reported:
            self._stuck_display_reported = True
            self.perror(f"Disabling the bottom toolbar during commands: {error}")

    @contextlib.contextmanager
    def _command_toolbar_context(self) -> Generator[None]:
        """Display the toolbar around commands launched by the interactive command loop."""
        toolbar: command_toolbar.CommandToolbar | None = None

        def stop() -> None:
            if toolbar is not None:
                self._stop_command_toolbar(toolbar)

        # The toolbar starts inside the block which stops it, so that a Ctrl-C which arrives once it is returned finds it
        # stopped too.
        finish = self._display_protection.finishing(stop)
        with finish, finish:
            toolbar = self._start_command_toolbar()
            yield

    def get_rprompt(self) -> AnyFormattedText:
        """Provide text to populate the prompt-toolkit right prompt.

        This method is called by prompt-toolkit while at the main prompt if ``enable_rprompt``
        was set to ``True`` during initialization. Because prompt-toolkit executes this callback
        on every UI refresh (such as on every keypress or at scheduled refresh intervals), keeping
        this function highly optimized is critical to ensuring the CLI remains responsive.

        Override this if you want a right prompt displaying contextual information useful for
        your application. This could be information like the current Git branch, time, or current
        working directory that is displayed without cluttering the main input area.

        :return: Content to populate the right prompt.
        """
        return None

    def tokens_for_completion(self, line: str, begidx: int, endidx: int) -> tuple[list[str], list[str]]:
        """Get all tokens through the one being completed, used by completion functions.

        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :return: A 2 item tuple where the items are
                 **On Success**
                 - tokens: list of unquoted tokens - this is generally the list needed for completion functions
                 - raw_tokens: list of tokens with any quotes preserved = this can be used to know if a token was quoted
                 or is missing a closing quote
                 Both lists are guaranteed to have at least 1 item. The last item in both lists is the token being tab
                 completed
                 **On Failure**
                 - Two empty lists
        """
        unclosed_quote = ""
        quotes_to_try = [*constants.QUOTES]

        tmp_line = line[:endidx]
        tmp_endidx = endidx

        # Parse the line into tokens
        while True:
            try:
                initial_tokens = shlex_split(tmp_line[:tmp_endidx])

                # If the cursor is at an empty token outside of a quoted string,
                # then that is the token being completed. Add it to the list.
                if not unclosed_quote and begidx == tmp_endidx:
                    initial_tokens.append("")
                break
            except ValueError as ex:
                # Make sure the exception was due to an unclosed quote and
                # we haven't exhausted the closing quotes to try
                if str(ex) == "No closing quotation" and quotes_to_try:
                    # Add a closing quote and try to parse again
                    unclosed_quote = quotes_to_try[0]
                    quotes_to_try = quotes_to_try[1:]

                    tmp_line = line[:endidx]
                    tmp_line += unclosed_quote
                    tmp_endidx = endidx + 1
                else:  # pragma: no cover
                    # The parsing error is not caused by unclosed quotes.
                    # Return empty lists since this means the line is malformed.
                    return [], []

        # Further split tokens on punctuation characters
        raw_tokens = self.statement_parser.split_on_punctuation(initial_tokens)

        # Save the unquoted tokens
        tokens = [su.strip_quotes(cur_token) for cur_token in raw_tokens]

        # If the token being completed had an unclosed quote, we need
        # to remove the closing quote that was added in order for it
        # to match what was on the command line.
        if unclosed_quote:
            raw_tokens[-1] = raw_tokens[-1][:-1]

        return tokens, raw_tokens

    def basic_complete(
        self,
        text: str,
        line: str,  # noqa: ARG002
        begidx: int,  # noqa: ARG002
        endidx: int,  # noqa: ARG002
        match_against: Iterable[str | CompletionItem],
        *,
        sort: bool = True,
    ) -> Completions:
        """Perform completion without considering line contents or cursor position.

        Strings are matched directly while CompletionItems are matched against their 'text' member.

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :param match_against: the items being matched against
        :param sort: if True, then results will be sorted. If False, then items will
                     be in the same order they appeared in match_against.
        :return: a Completions object
        """
        matches: list[CompletionItem] = []

        for item in match_against:
            candidate = item.text if isinstance(item, CompletionItem) else item
            if candidate.startswith(text):
                matches.append(item if isinstance(item, CompletionItem) else CompletionItem(item))

        return Completions(items=matches, is_sorted=not sort)

    def delimiter_complete(
        self,
        text: str,
        line: str,
        begidx: int,
        endidx: int,
        match_against: Iterable[str],
        delimiter: str,
    ) -> Completions:
        """Perform completion against a list but each match is split on a delimiter.

        Only the portion of the match being completed is shown as the completion suggestions.
        This is useful if you match against strings that are hierarchical in nature and have a
        common delimiter.

        An easy way to illustrate this concept is path completion since paths are just directories/files
        delimited by a slash. If you are completing items in /home/user you don't get the following
        as suggestions:

        /home/user/file.txt     /home/user/program.c
        /home/user/maps/        /home/user/cmd2.py

        Instead you are shown:

        file.txt                program.c
        maps/                   cmd2.py

        For a large set of data, this can be visually more pleasing and easier to search.

        Another example would be strings formatted with the following syntax: company::department::name
        In this case the delimiter would be :: and the user could easily narrow down what they are looking
        for if they were only shown suggestions in the category they are at in the string.

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :param match_against: the list being matched against
        :param delimiter: what delimits each portion of the matches (ex: paths are delimited by a slash)
        :return: a Completions object
        """
        basic_completions = self.basic_complete(text, line, begidx, endidx, match_against)
        if not basic_completions:
            return Completions()

        match_strings = basic_completions.to_strings()

        # Calculate what portion of the match we are completing
        common_prefix = su.common_prefix(match_strings)
        prefix_tokens = common_prefix.split(delimiter)
        display_token_index = len(prefix_tokens) - 1

        # Remove from each match everything after where the user is completing.
        # This approach can result in duplicates so we will filter those out.
        # Each result is stored with its display value and whether it is a full item.
        unique_results: dict[str, tuple[str, bool]] = {}

        for cur_match in match_strings:
            match_tokens = cur_match.split(delimiter)

            full_value = delimiter.join(match_tokens[: display_token_index + 1])
            display_val = match_tokens[display_token_index]

            # If there are more tokens, then we aren't done completing a full item
            is_full_item = len(match_tokens) <= display_token_index + 1
            if not is_full_item:
                full_value += delimiter
                display_val += delimiter

            if full_value not in unique_results:
                unique_results[full_value] = (display_val, is_full_item)

        # A match which isn't a full item leaves an open quote for the rest of the item.
        # Marking each match lets a full item which is offered alongside it close the quote.
        items = [
            CompletionItem(
                value=value,
                display=display,
                _allow_finalization=is_full_item,
            )
            for value, (display, is_full_item) in unique_results.items()
        ]

        # A single match is finalized according to this flag instead of its own
        allow_finalization = not (len(items) == 1 and not items[0]._allow_finalization)

        return Completions(items, allow_finalization=allow_finalization)

    @staticmethod
    def _complete_users(text: str, add_trailing_sep_if_dir: bool) -> Completions:
        """Complete ~ and ~user strings.

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param add_trailing_sep_if_dir: whether a trailing separator should be appended to directory completions
        :return: a Completions object
        """
        items: list[CompletionItem] = []

        # Windows lacks the pwd module so we can't get a list of users.
        # Instead we will return a result once the user enters text that
        # resolves to an existing home directory.
        if sys.platform.startswith("win"):
            expanded_path = os.path.expanduser(text)
            if os.path.isdir(expanded_path):
                user = text
                if add_trailing_sep_if_dir:
                    user += os.path.sep
                items.append(CompletionItem(user))
        else:
            import pwd

            # Iterate through a list of users from the password database
            for cur_pw in pwd.getpwall():
                # Check if the user has an existing home dir
                if os.path.isdir(cur_pw.pw_dir):
                    # Add a ~ to the user to match against text
                    cur_user = "~" + cur_pw.pw_name
                    if cur_user.startswith(text):
                        if add_trailing_sep_if_dir:
                            cur_user += os.path.sep
                        items.append(CompletionItem(cur_user))

        # Since all ~user matches resolve to directories, set allow_finalization to False
        # so the user can continue into the subdirectory structure.
        return Completions(items=items, allow_finalization=False)

    def path_complete(
        self,
        text: str,
        line: str,
        begidx: int,  # noqa: ARG002
        endidx: int,
        *,
        path_filter: Callable[[str], bool] | None = None,
    ) -> Completions:
        """Perform completion of local file system paths.

        Apart from a leading ``~``, which refers to a user's home directory, every character in ``text`` is
        matched literally. Glob characters like ``*``, ``?``, and ``[`` are not expanded, and they are not
        escaped in the results.

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :param path_filter: optional filter function that determines if a path belongs in the results
                            this function takes a path as its argument and returns True if the path should
                            be kept in the results
        :return: a Completions object
        """
        add_trailing_sep_if_dir = line[endidx : endidx + 1] not in (os.path.sep, os.path.altsep)

        # glob can change the separators in its results. Keep the typed directory so prompt-toolkit
        # can extend the common prefix without replacing any text before the cursor.
        typed_directory = text.removesuffix(os.path.basename(text))
        if text.startswith("~") and not typed_directory:
            return self._complete_users(text, add_trailing_sep_if_dir)

        search_str = os.path.expanduser(text) if typed_directory else os.path.join(os.getcwd(), text)

        # Find all matching path completions
        matches = glob.glob(glob.escape(search_str) + "*")

        # Filter out results that don't belong
        if path_filter is not None:
            matches = [c for c in matches if path_filter(c)]

        if not matches:
            return Completions()

        # If we have a single match and it's a directory, then don't append a space or closing quote
        allow_finalization = not (len(matches) == 1 and os.path.isdir(matches[0]))

        trailing_sep = os.path.altsep if os.path.altsep and typed_directory.endswith(os.path.altsep) else os.path.sep
        items = []
        for match in matches:
            name = os.path.basename(match)
            is_dir = os.path.isdir(match)
            if add_trailing_sep_if_dir and is_dir:
                name += trailing_sep

            # A directory is not the end of a path, so it leaves an open quote for the rest of the path
            items.append(CompletionItem(value=typed_directory + name, display=name, _allow_finalization=not is_dir))

        return Completions(items=items, allow_finalization=allow_finalization)

    def shell_cmd_complete(
        self, text: str, line: str, begidx: int, endidx: int, *, complete_blank: bool = False
    ) -> Completions:
        """Perform completion of executables either in a user's path or a given path.

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :param complete_blank: If True, then a blank will complete all shell commands in a user's path. If False, then
                               no completion is performed. Defaults to False to match Bash shell behavior.
        :return: a Completions object
        """
        # Don't complete anything if no shell command has been started
        if not complete_blank and not text:
            return Completions()

        # If the search text is a bare command name (no '~' or path separator), complete executables from PATH
        if not text.startswith("~") and os.path.sep not in text and (os.path.altsep is None or os.path.altsep not in text):
            items = [CompletionItem(exe) for exe in utils.get_exes_in_path(text)]
            return Completions(items=items)

        # Otherwise look for executables in the given path
        return self.path_complete(
            text, line, begidx, endidx, path_filter=lambda path: os.path.isdir(path) or os.access(path, os.X_OK)
        )

    def _redirect_complete(self, text: str, line: str, begidx: int, endidx: int, compfunc: BoundCompleter) -> Completions:
        """First completion function for all commands, called by complete().

        It determines if it should complete for redirection (|, >, >>) or use the
        completer function for the current command.

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :param compfunc: the completer function for the current command
                         this will be called if we aren't completing for redirection
        :return: a Completions object
        """
        # Get all tokens through the one being completed. We want the raw tokens
        # so we can tell if redirection strings are quoted and ignore them.
        _, raw_tokens = self.tokens_for_completion(line, begidx, endidx)
        if not raw_tokens:  # pragma: no cover
            return Completions()

        # Must at least have the command
        if len(raw_tokens) > 1:
            # True when command line contains any redirection tokens
            has_redirection = False

            # True when the first redirection token is a pipe, which means everything after it is passed to a shell
            piped_to_shell = False

            # Keep track of state while examining tokens
            in_pipe = False
            in_file_redir = False
            do_shell_completion = False
            do_path_completion = False
            prior_token = None

            for cur_token in raw_tokens:
                # Process redirection tokens
                if cur_token in constants.REDIRECTION_TOKENS:
                    if not has_redirection:
                        piped_to_shell = cur_token == constants.REDIRECTION_PIPE
                    has_redirection = True

                    # Check if we are at a pipe
                    if cur_token == constants.REDIRECTION_PIPE:
                        # Do not complete bad syntax (e.g cmd | |)
                        if prior_token == constants.REDIRECTION_PIPE:
                            return Completions()

                        in_pipe = True
                        in_file_redir = False

                    # Otherwise this is a file redirection token
                    else:
                        if prior_token in constants.REDIRECTION_TOKENS or in_file_redir:
                            # Do not complete bad syntax (e.g cmd | >) (e.g cmd > blah >)
                            return Completions()

                        in_pipe = False
                        in_file_redir = True

                # Only complete after redirection tokens if redirection is allowed
                elif self.allow_redirection:
                    do_shell_completion = False
                    do_path_completion = False

                    if prior_token == constants.REDIRECTION_PIPE:
                        do_shell_completion = True
                    elif in_pipe or prior_token in (constants.REDIRECTION_OVERWRITE, constants.REDIRECTION_APPEND):
                        do_path_completion = True

                prior_token = cur_token

            if do_shell_completion or do_path_completion:
                completer = self.shell_cmd_complete if do_shell_completion else self.path_complete
                completions = completer(text, line, begidx, endidx)
                return self._for_shell(completions) if piped_to_shell else completions

            # If there were redirection strings anywhere on the command line, then we
            # are no longer completing for the current command
            if has_redirection:
                return Completions()

        # Call the command's completer function
        return compfunc(text, line, begidx, endidx)

    def _perform_completion(
        self, text: str, line: str, begidx: int, endidx: int, custom_settings: utils.CustomCompletionSettings | None = None
    ) -> Completions:
        """Perform the actual completion, helper function for complete().

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :param custom_settings: optional prepopulated completion settings
        :return: a Completions object
        """
        # If custom_settings is None, then we are completing a command's argument.
        # Parse the command line to get the command token.
        command = ""
        if custom_settings is None:
            partial_statement = self.statement_parser.parse_command_only(line)
            command = partial_statement.command

            # Malformed command line (e.g. quoted command token)
            if not command:
                return Completions()

            expanded_line = partial_statement.command_and_args

            if not expanded_line[-1:].isspace():
                # Unquoted trailing whitespace gets stripped by parse_command_only().
                # Restore it since line is only supposed to be lstripped when passed
                # to completer functions according to the Python cmd docs. Regardless
                # of what type of whitespace (' ', \n) was stripped, just append spaces
                # since shlex treats whitespace characters the same when splitting.
                rstripped_len = len(line) - len(line.rstrip())
                expanded_line += " " * rstripped_len

            # Fix the index values if expanded_line has a different size than line
            if len(expanded_line) != len(line):
                diff = len(expanded_line) - len(line)
                begidx += diff
                endidx += diff

            # Overwrite line to pass into completers
            line = expanded_line

        # Get all tokens through the one being completed
        tokens, raw_tokens = self.tokens_for_completion(line, begidx, endidx)
        if not tokens:  # pragma: no cover
            return Completions()

        # Determine the completer function to use for the command's argument
        completer_func: BoundCompleter
        if custom_settings is None:
            # Check if a macro was entered
            if command in self.macros:
                completer_func = self.macro_arg_complete

            # Check if a command was entered
            elif command in self.get_all_commands():
                # Get the completer function for this command
                func_attr = getattr(self, constants.COMPLETER_FUNC_PREFIX + command, None)

                if func_attr is not None:
                    completer_func = func_attr
                else:
                    # There's no completer function, next see if the command uses argparse
                    command_func = self.get_command_func(command)
                    parser = None if command_func is None else self.command_parsers.get(command_func)

                    if command_func is not None and parser is not None:
                        # Get arguments for complete()
                        spec = self.get_argparse_command_spec(command_func)
                        preserve_quotes = spec is not None and spec.preserve_quotes
                        cmd_set = self.find_commandset_for_command(command)

                        # Create the argparse completer
                        completer = parser.completer_class(parser, self)

                        completer_func = functools.partial(
                            completer.complete, tokens=raw_tokens[1:] if preserve_quotes else tokens[1:], cmd_set=cmd_set
                        )
                    else:
                        completer_func = self.completedefault  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

            # Not a recognized macro or command
            else:
                completer_func = self.completedefault  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        # Otherwise we are completing the command token or performing custom completion
        else:
            # Create the argparse completer
            completer = custom_settings.parser.completer_class(custom_settings.parser, self)

            completer_func = functools.partial(
                completer.complete, tokens=raw_tokens if custom_settings.preserve_quotes else tokens, cmd_set=None
            )

        # Text we need to remove from completions later
        text_to_remove = ""

        # Get the token being completed with any opening quote preserved
        raw_completion_token = raw_tokens[-1]

        # Used for adding quotes to the completion token
        completion_token_quote = ""

        # Check if the token being completed has an opening quote
        if raw_completion_token and raw_completion_token[0] in constants.QUOTES:
            # Since the token is still being completed, we know the opening quote is unclosed.
            # Save the quote so we can add a matching closing quote later.
            completion_token_quote = raw_completion_token[0]

            # Cmd2Completer still performs word breaks after a quote. Therefore, something like quoted search
            # text with a space would have resulted in begidx pointing to the middle of the token we
            # we want to complete. Figure out where that token actually begins and save the beginning
            # portion of it that was not part of the text prompt-toolkit gave us. We will remove it from the
            # completions later since prompt-toolkit expects them to start with the original text.
            actual_begidx = line[:endidx].rfind(tokens[-1])

            if actual_begidx != begidx:
                text_to_remove = line[actual_begidx:begidx]

                # Adjust text and where it begins so the completer routines
                # get unbroken search text to complete on.
                text = text_to_remove + text
                begidx = actual_begidx

        # Attempt completion for redirection first, and if that isn't occurring,
        # call the completer function for the current command
        completions = self._redirect_complete(text, line, begidx, endidx, completer_func)
        if not completions:
            return Completions()

        _add_opening_quote = False
        _quote_char = completion_token_quote

        # Check if we need to add an opening quote
        if not completion_token_quote:
            matches = completions.to_strings()

            # Matches which are being passed to a shell need quotes if any of them has a character special to it
            if completions._quote_for_shell:
                _quote_char = utils._shell_quote_char(matches)
                _add_opening_quote = bool(_quote_char)

            # Everything else only needs quotes to keep a match with a space as a single token
            elif any(" " in match for match in matches):
                _add_opening_quote = True

                # Determine best quote (single vs double) based on text content
                _quote_char = "'" if any('"' in t for t in matches) else '"'

        # Check if we need to remove text from the beginning of completions
        elif text_to_remove:
            new_items = [
                dataclasses.replace(
                    item,
                    text=item.text.replace(text_to_remove, "", 1),
                )
                for item in completions
            ]
            completions = dataclasses.replace(completions, items=new_items)

        return dataclasses.replace(completions, _add_opening_quote=_add_opening_quote, _quote_char=_quote_char)

    def complete(
        self,
        text: str,
        line: str,
        begidx: int,
        endidx: int,
        custom_settings: utils.CustomCompletionSettings | None = None,
    ) -> Completions:
        """Handle completion for an input line.

        :param text: the current word that user is typing
        :param line: current input line
        :param begidx: beginning index of text
        :param endidx: ending index of text
        :param custom_settings: used when not completing the main command line
        :return: a Completions object
        """
        try:
            # lstrip the original line
            orig_line = line
            line = orig_line.lstrip()
            num_stripped = len(orig_line) - len(line)

            # Calculate new indexes for the stripped line. If the cursor is at a position before the end of a
            # line of spaces, then the following math could result in negative indexes. Enforce a max of 0.
            begidx = max(begidx - num_stripped, 0)
            endidx = max(endidx - num_stripped, 0)

            # Shortcuts are not word break characters when completing. Therefore, shortcuts become part
            # of the text variable if there isn't a word break, like a space, after it. We need to remove it
            # from text and update the indexes. This only applies if we are at the beginning of the command line.
            shortcut_to_restore = ""
            if begidx == 0 and custom_settings is None:
                for shortcut, _ in self.statement_parser.shortcuts:
                    if text.startswith(shortcut):
                        # Save the shortcut to restore later
                        shortcut_to_restore = shortcut

                        # Adjust text and where it begins
                        text = text[len(shortcut_to_restore) :]
                        begidx += len(shortcut_to_restore)
                        break
                else:
                    # No shortcut was found. Complete the command token.
                    parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(add_help=False)
                    parser.add_argument(
                        "command",
                        metavar="COMMAND",
                        help="command, alias, or macro name",
                        choices=self._get_commands_aliases_and_macros_choices(),
                    )
                    custom_settings = utils.CustomCompletionSettings(parser)

            completions = self._perform_completion(text, line, begidx, endidx, custom_settings)

            # Check if we need to restore a shortcut in the completion text
            # so it doesn't get erased from the command line.
            if completions and shortcut_to_restore:
                new_items = [
                    dataclasses.replace(
                        item,
                        text=shortcut_to_restore + item.text,
                    )
                    for item in completions
                ]

                # Update items and set _quote_from_offset so that any auto-inserted
                # opening quote is placed after the shortcut.
                completions = dataclasses.replace(
                    completions,
                    items=new_items,
                    _search_text_offset=len(shortcut_to_restore),
                )

            # Swap between COLUMN and MULTI_COLUMN style based on the number of matches.
            if len(completions) > self.max_column_completion_results:
                self.active_session.complete_style = CompleteStyle.MULTI_COLUMN
            else:
                self.active_session.complete_style = CompleteStyle.COLUMN

            return completions  # noqa: TRY300

        except CompletionError as ex:
            error_msg = str(ex)
            formatted_error = ""

            # Don't display anything if the error is blank (e.g. _NoResultsError for an argument which suppresses hints)
            if error_msg:
                # _NoResultsError completion hints already include a trailing "\n".
                end = "" if isinstance(ex, argparse_completer._NoResultsError) else "\n"

                console = Cmd2GeneralConsole(file=self.stdout)
                with console.capture() as capture:
                    console.print(
                        error_msg,
                        style=Cmd2Style.ERROR if ex.apply_style else "",
                        end=end,
                    )
                formatted_error = capture.get()
            return Completions(error=formatted_error)
        except Exception as ex:  # noqa: BLE001
            formatted_exception = self.format_exception(ex)
            return Completions(error=formatted_exception)

    def in_script(self) -> bool:
        """Return whether a text script is running."""
        return self._current_script_dir is not None

    def in_pyscript(self) -> bool:
        """Return whether running inside a Python shell or pyscript."""
        return self._in_py

    @property
    def aliases(self) -> dict[str, str]:
        """Read-only property to access the aliases stored in the StatementParser."""
        return self.statement_parser.aliases

    def get_names(self) -> list[str]:
        """Return an alphabetized list of names comprising the attributes of the cmd2 class instance."""
        return dir(self)

    def get_all_commands(self) -> list[str]:
        """Return a list of all commands."""
        return [
            name[len(constants.COMMAND_FUNC_PREFIX) :]
            for name in self.get_names()
            if name.startswith(constants.COMMAND_FUNC_PREFIX) and callable(getattr(self, name))
        ]

    def get_visible_commands(self) -> list[str]:
        """Return a list of commands that have not been hidden or disabled."""
        return [
            command
            for command in self.get_all_commands()
            if command not in self.hidden_commands and command not in self.disabled_commands
        ]

    def _get_alias_choices(self) -> Choices:
        """Return list of alias names and values as Choices."""
        items: list[CompletionItem] = []

        for name, value in self.aliases.items():
            items.append(CompletionItem(name, display_meta=value, table_data=[value]))

        return Choices(items=items)

    def _get_macro_choices(self) -> Choices:
        """Return list of macro names and values as Choices."""
        items: list[CompletionItem] = []

        for name, macro in self.macros.items():
            items.append(CompletionItem(name, display_meta=macro.value, table_data=[macro.value]))

        return Choices(items=items)

    def _get_settable_choices(self) -> Choices:
        """Return list of Settable names, values, and descriptions as Choices."""
        items: list[CompletionItem] = []

        for name, settable in self.settables.items():
            value_str = str(settable.value)
            table_data = [
                value_str,
                settable.description,
            ]
            display_meta = f"[Current: {su.stylize(value_str, Style(bold=True))}] {settable.description}"
            items.append(CompletionItem(name, display_meta=display_meta, table_data=table_data))

        return Choices(items=items)

    def _get_commands_aliases_and_macros_choices(self) -> Choices:
        """Return a list of visible commands, aliases, and macros as Choices."""
        items: list[CompletionItem] = []

        # Add commands
        for command in self.get_visible_commands():
            command_func = self.get_command_func(command)
            if command_func is not None:
                description = strip_doc_annotations(command_func.__doc__).splitlines()[0] if command_func.__doc__ else ""
                items.append(CompletionItem(command, display_meta=description))

        # Add aliases
        for name, value in self.aliases.items():
            items.append(CompletionItem(name, display_meta=f"Alias for: {value}"))

        # Add macros
        for name, macro in self.macros.items():
            items.append(CompletionItem(name, display_meta=f"Macro: {macro.value}"))

        return Choices(items=items)

    def get_help_topics(self) -> list[str]:
        """Return a list of help topics."""
        all_topics = [
            name[len(constants.HELP_FUNC_PREFIX) :]
            for name in self.get_names()
            if name.startswith(constants.HELP_FUNC_PREFIX) and callable(getattr(self, name))
        ]

        # Filter out hidden and disabled commands
        return [topic for topic in all_topics if topic not in self.hidden_commands and topic not in self.disabled_commands]

    def sigint_handler(
        self,
        signum: int,
        frame: FrameType | None,
    ) -> None:
        """Signal handler for SIGINTs which typically come from Ctrl-C events.

        If you need custom SIGINT behavior, then override this method. It interrupts whatever the main thread is
        doing, which may be a write. Python raises a RuntimeError if a signal handler then writes to the same stream.

        :param signum: signal number
        :param frame: the current stack frame or None
        """
        # Let a write above the toolbar finish first
        toolbar = self._command_toolbar
        if toolbar is not None and toolbar.sigint_hold.hold(lambda: Cmd.sigint_handler(self, signum, frame)):
            return

        if self._cur_pipe_proc_reader is not None:
            # Pass the SIGINT to the current pipe process
            self._cur_pipe_proc_reader.send_sigint()

        # Check if we are allowed to re-raise the KeyboardInterrupt
        if not self.sigint_protection:
            raise_interrupt = True
            if self.current_command is not None:
                command_set = self.find_commandset_for_command(self.current_command.command)
                if command_set is not None:
                    raise_interrupt = not command_set.sigint_handler()
            if raise_interrupt:
                self._raise_keyboard_interrupt()

    def termination_signal_handler(self, signum: int, _: FrameType | None) -> None:
        """Signal handler for SIGHUP and SIGTERM. Only runs on Linux and Mac.

        SIGHUP - received when terminal window is closed
        SIGTERM - received when this app has been requested to terminate

        The basic purpose of this method is to call sys.exit() so our exit handler will run
        and save the persistent history file. If you need more complex behavior like killing
        threads and performing cleanup, then override this method.

        :param signum: signal number
        :param _: the current stack frame or None
        """
        # POSIX systems add 128 to signal numbers for the exit code
        sys.exit(128 + signum)

    def _raise_keyboard_interrupt(self) -> None:
        """Raise a KeyboardInterrupt, and ensure the new prompt is on a line by itself."""
        # The terminal shows the ^C, so a redirected command's line is ended once its output goes to the terminal again.
        self._line_interrupted = self._redirecting
        if not self._redirecting:
            # The console may be in the middle of printing something. A new one does not print that as well.
            self._console_cache.clear()
            try:
                self.poutput()
            except (OSError, RuntimeError, ValueError):
                # The signal arrived during a write to the same stream, as it mostly does while the terminal can't keep
                # up. Python lets nothing else write to it until that write has ended.
                self._line_interrupted = True
        raise KeyboardInterrupt("Got a keyboard interrupt")

    def _end_interrupted_line(self) -> None:
        """Put the new prompt on a line by itself, if a Ctrl-C could not do that when it arrived."""
        if not self._line_interrupted or self._redirecting:
            return
        self._line_interrupted = False

        # While the toolbar is displayed, the terminal shows no ^C, and the toolbar ends an unfinished line as it stops.
        if command_toolbar.writes_above_toolbar(self.stdout):
            return

        # The command has ended, so there is nothing left for another Ctrl-C to interrupt
        with contextlib.suppress(KeyboardInterrupt):
            self.poutput()

    def pre_prompt(self) -> None:
        """Ran just before the prompt is displayed (and after the event loop has started).

        This is the ideal location to update `self.prompt` or any other state that should
        be current when the prompt appears.
        """

    def precmd(self, statement: Statement | str) -> Statement:
        """Ran just before the command is executed by [cmd2.Cmd.onecmd][] and after adding it to history (cmd Hook method).

        :param statement: subclass of str which also contains the parsed input
        :return: a potentially modified version of the input Statement object

        See [cmd2.Cmd.register_postparsing_hook][] and [cmd2.Cmd.register_precmd_hook][] for more robust ways
        to run hooks before the command is executed. See [Hooks](../features/hooks.md) for more information.
        """
        return Statement(statement) if not isinstance(statement, Statement) else statement

    def postcmd(self, stop: bool, statement: Statement | str) -> bool:  # noqa: ARG002
        """Ran just after a command is executed by [cmd2.Cmd.onecmd][] (cmd inherited Hook method).

        :param stop: return `True` to request the command loop terminate
        :param statement: subclass of str which also contains the parsed input

        See [cmd2.Cmd.register_postcmd_hook][] and [cmd2.Cmd.register_cmdfinalization_hook][] for more robust ways
        to run hooks after the command is executed. See [Hooks](../features/hooks.md) for more information.
        """
        return stop

    def preloop(self) -> None:
        """Ran once when the [cmd2.Cmd.cmdloop][] method is called (cmd inherited Hook method).

        This method is a stub that does nothing and exists to be overridden by subclasses.

        See [cmd2.Cmd.register_preloop_hook][] for a more robust wayto run hooks before the command loop begins.
        See [Hooks](../features/hooks.md) for more information.
        """

    def postloop(self) -> None:
        """Ran once when the [cmd2.Cmd.cmdloop][] method is about to return (cmd inherited Hook Method).

        This method is a stub that does nothing and exists to be overridden by subclasses.

        See [cmd2.Cmd.register_postloop_hook][] for a more robust way to run hooks after the command loop completes.
        See [Hooks](../features/hooks.md) for more information.
        """

    def onecmd_plus_hooks(
        self,
        line: str,
        *,
        add_to_history: bool = True,
        raise_keyboard_interrupt: bool = False,
        py_bridge_call: bool = False,
    ) -> bool:
        """Top-level function called by cmdloop() to handle parsing a line and running the command and all of its hooks.

        :param line: command line to run
        :param add_to_history: If True, then add this command to history. Defaults to True.
        :param raise_keyboard_interrupt: if True, then KeyboardInterrupt exceptions will be raised if stop isn't already
                                         True. This is used when running commands in a loop to be able to stop the whole
                                         loop and not just the current command. Defaults to False.
        :param py_bridge_call: This should only ever be set to True by PyBridge to signify the beginning
                               of an app() call from Python. It is used to enable/disable the storage of the
                               command's stdout.
        :return: True if running of commands should stop
        """
        stop = False
        statement = None
        previous_pager_failure = self._pager_failure.in_command
        self._pager_failure.in_command = False

        mcp = self._mcp
        commands_in_progress = mcp._in_progress.commands if mcp is not None else 0
        try:
            if mcp is not None:
                mcp._in_progress.commands = commands_in_progress + 1

            # Convert the line into a Statement
            statement = self._input_line_to_statement(line)

            # call the postparsing hooks
            postparsing_data = plugin.PostparsingData(False, statement)
            for postparsing_func in self._postparsing_hooks:
                postparsing_data = postparsing_func(postparsing_data)
                if postparsing_data.stop:
                    break

            # unpack the postparsing_data object
            statement = postparsing_data.statement
            stop = postparsing_data.stop
            if stop:
                # we should not run the command, but
                # we need to run the finalization hooks
                raise EmptyStatement  # noqa: TRY301

            redir_saved_state: utils.RedirectionSavedState | None = None

            def restore() -> None:
                # A command on another thread also keeps cmd2's handler from raising while its pipe process ends.
                with self.sigint_protection:
                    if redir_saved_state is not None and statement is not None:
                        self._restore_output(statement, redir_saved_state)

                    if py_bridge_call:
                        # Stop saving command's stdout before command finalization hooks run
                        self.stdout.pause_storage = True  # type: ignore[attr-defined]  # ty: ignore[invalid-assignment]

            # Restore stuff even if a Ctrl-C arrives before there is protection to hold it off
            restoring = self._display_protection.finishing(restore)
            with restoring, restoring:
                try:
                    # Get sigint protection while we set up redirection. A handler other than cmd2's is held off as well: what
                    # restores self.stdout would be lost if it raised before that has been returned.
                    with self._display_protection:
                        if py_bridge_call:
                            # Start saving command's stdout at this point
                            self.stdout.pause_storage = False  # type: ignore[attr-defined]  # ty: ignore[invalid-assignment]

                        redir_saved_state = self._redirect_output(statement)

                    timestart = dt.datetime.now(tz=dt.timezone.utc)

                    # precommand hooks
                    precmd_data = plugin.PrecommandData(statement)
                    for precmd_func in self._precmd_hooks:
                        precmd_data = precmd_func(precmd_data)
                    statement = precmd_data.statement

                    # call precmd() for compatibility with cmd.Cmd
                    statement = self.precmd(statement)

                    # go run the command function
                    stop = self.onecmd(statement, add_to_history=add_to_history)

                    # postcommand hooks
                    postcmd_data = plugin.PostcommandData(stop, statement)
                    for postcmd_func in self._postcmd_hooks:
                        postcmd_data = postcmd_func(postcmd_data)

                    # retrieve the final value of stop, ignoring any statement modification from the hooks
                    stop = postcmd_data.stop

                    # call postcmd() for compatibility with cmd.Cmd
                    stop = self.postcmd(stop, statement)

                    if self.timing:
                        self.perror(f"Elapsed: {dt.datetime.now(tz=dt.timezone.utc) - timestart}", style=None)
                except ConsoleBrokenPipeError as ex:
                    self._handle_console_broken_pipe(ex)
        except (SkipPostcommandHooks, EmptyStatement):
            # Don't do anything, but do allow command finalization hooks to run
            pass
        except Cmd2ShlexError as ex:
            self.perror(f"Invalid syntax: {ex}")
        except RedirectionError as ex:
            self.perror(ex)
        except KeyboardInterrupt:
            if raise_keyboard_interrupt and not stop:
                raise
        except SystemExit as ex:
            if isinstance(ex.code, int):
                self.exit_code = ex.code
            stop = True
        except PassThroughException as ex:
            raise ex.wrapped_ex from None
        except Exception as ex:  # noqa: BLE001
            self.pexcept(ex)
        finally:
            try:
                try:
                    self._end_interrupted_line()
                    stop = self._run_cmdfinalization_hooks(stop, statement)
                except ConsoleBrokenPipeError as ex:
                    self._handle_console_broken_pipe(ex)
            except KeyboardInterrupt:
                if raise_keyboard_interrupt and not stop:
                    raise
            except SystemExit as ex:
                if isinstance(ex.code, int):
                    self.exit_code = ex.code
                stop = True
            except PassThroughException as ex:
                raise ex.wrapped_ex from None
            except Exception as ex:  # noqa: BLE001
                self.pexcept(ex)
            finally:
                self._pager_failure.in_command = previous_pager_failure
                if mcp is not None:
                    # Not one less than it is: where Ctrl-C came just before a nested command got here, it is one too many.
                    mcp._in_progress.commands = commands_in_progress
                    try:
                        mcp._mcp_rebuild()
                    except KeyboardInterrupt:  # sigint_protection holds off no handler but the one which cmdloop() installs
                        if raise_keyboard_interrupt and not stop:
                            raise

        return stop

    def _run_cmdfinalization_hooks(self, stop: bool, statement: Statement | None) -> bool:
        """Run the command finalization hooks."""
        if threading.current_thread() is threading.main_thread():
            # The command loop runs here, and a prompt is what comes next. Nothing else is to have the terminal by then.
            # The prompt uses the reserved rows as well, so they are not given back.
            known = self._display_holding_terminal is not None
            quiet = False
            try:
                with self._quiesce_bottom_toolbar():
                    quiet = True
                    self._restore_terminal_settings()
                    return self._call_cmdfinalization_hooks(stop, statement)
            except command_toolbar._DisplayStillRunningError as exc:
                if quiet:
                    # An error of a hook's, or of the display which was to go on after them
                    raise
                # The display keeps the terminal, whose settings are left as they are. The hooks may have a file or a
                # connection to close, and need no terminal for it.
                if not known:
                    self._report_stuck_display(exc)
            return self._call_cmdfinalization_hooks(stop, statement)

        # The terminal is not this thread's to take. A toolbar which another thread's command shows stays, and so does a
        # pager which someone is reading. A display sets the terminal back as it stops, and none starts while the
        # lock is held. A display's own thread, where a toolbar's callback can run a command, is in its display. One which
        # would not stop still reads keys from the terminal.
        if not command_toolbar.on_display_thread():
            with self._pager_lock:
                if (
                    self._command_toolbar is None
                    and self._command_toolbar_starting is None
                    and self._pager_display is None
                    and self._display_holding_terminal is None
                ):
                    self._restore_terminal_settings()
        return self._call_cmdfinalization_hooks(stop, statement)

    def _restore_terminal_settings(self) -> None:
        """Before the next command runs, fix any terminal problems like those caused by binary characters printed to it."""
        # A command can run while a prompt-toolkit application holds the terminal in raw mode to read keys, as when
        # get_bottom_toolbar() runs one at the prompt or on a display's own thread. Restoring the settings then would leave
        # that application a cooked terminal, which echoes each key and passes keys on only at Enter. The application sets
        # them back as it stops.
        if (
            not sys.platform.startswith("win")
            and self._initial_termios_settings is not None
            and self.stdin.isatty()
            and get_app_or_none() is None
            and not command_toolbar.on_display_thread()
        ):
            import io
            import termios

            with self.sigint_protection, contextlib.suppress(io.UnsupportedOperation, termios.error):
                # This can fail if stdin is a pseudo-TTY, in which case we just ignore it
                termios.tcsetattr(self.stdin.fileno(), termios.TCSANOW, self._initial_termios_settings)

    def _call_cmdfinalization_hooks(self, stop: bool, statement: Statement | None) -> bool:
        """Call each command finalization hook with what the one before it returned."""
        data = plugin.CommandFinalizationData(stop, statement)
        for func in self._cmdfinalization_hooks:
            data = func(data)
        # retrieve the final value of stop, ignoring any
        # modifications to the statement
        return data.stop

    def runcmds_plus_hooks(
        self,
        cmds: Iterable[HistoryItem] | Iterable[str],
        *,
        add_to_history: bool = True,
        stop_on_keyboard_interrupt: bool = False,
    ) -> bool:
        """Run commands in an automated fashion from sources like text scripts or history replays.

        The prompt and command line for each command will be printed if echo is True.

        :param cmds: commands to run
        :param add_to_history: If True, then add these commands to history. Defaults to True.
        :param stop_on_keyboard_interrupt: if True, then stop running contents of cmds if Ctrl-C is pressed instead of moving
                                           to the next command in the list. This is used when the commands are part of a
                                           group, like a text script, which should stop upon Ctrl-C. Defaults to False.
        :return: True if running of commands should stop
        """
        for line in cmds:
            if isinstance(line, HistoryItem):
                line = line.raw  # noqa: PLW2901

            if self.echo:
                self.poutput(f"{self.prompt}{line}")

            try:
                if self.onecmd_plus_hooks(
                    line, add_to_history=add_to_history, raise_keyboard_interrupt=stop_on_keyboard_interrupt
                ):
                    return True
            except KeyboardInterrupt as ex:
                if stop_on_keyboard_interrupt:
                    self.perror(ex)
                    break

        return False

    def _check_statement_complete(self, line: str) -> Statement:
        """Check if the given line is a complete statement.

        :param line: the current input string to check
        :return: the completed Statement
        :raises Cmd2ShlexError: if a shlex error occurs on a non-multiline command
        :raises IncompleteStatement: if more input is needed for multiline
        :raises EmptyStatement: if the command is blank
        """
        try:
            statement = self.statement_parser.parse(line)

            # Check if we have a finished multiline command or a standard command
            if (statement.multiline_command and statement.terminator) or not statement.multiline_command:
                if not statement.command:
                    raise EmptyStatement
                return statement

        except Cmd2ShlexError:
            # Check if the error is occurring within a multiline command
            partial_statement = self.statement_parser.parse_command_only(line)
            if not partial_statement.multiline_command:
                # It's a standard command with a quoting error, raise it
                raise

        # If we reached here, the statement is incomplete:
        # - Multiline command missing a terminator
        # - Multiline command with an unclosed quotation mark
        raise IncompleteStatement

    def _complete_statement(self, line: str) -> Statement:
        """Keep accepting lines of input until the command is complete.

        :param line: the line being parsed
        :return: the completed Statement
        :raises Cmd2ShlexError: if a shlex error occurs (e.g. No closing quotation)
        :raises EmptyStatement: when the resulting Statement is blank
        """
        while True:
            try:
                return self._check_statement_complete(line)
            except IncompleteStatement:
                # If incomplete, we need to fetch the next line
                try:
                    try:
                        nextline = self._read_command_line(self.continuation_prompt)
                    except EOFError:
                        # Add a blank line, which serves as a command terminator.
                        nextline = "\n"
                        self.poutput(nextline)

                    line += f"\n{nextline}"

                except KeyboardInterrupt:
                    self.poutput("^C")
                    raise EmptyStatement from None

    def _input_line_to_statement(self, line: str) -> Statement:
        """Parse the user's input line and convert it to a Statement, ensuring that all macros are also resolved.

        :param line: the line being parsed
        :return: parsed command line as a Statement
        :raises Cmd2ShlexError: if a shlex error occurs (e.g. No closing quotation)
        :raises EmptyStatement: when the resulting Statement is blank
        """
        used_macros = []
        orig_line = None

        # Continue until all macros are resolved
        while True:
            # Get a complete statement (handling multiline input)
            statement = self._complete_statement(line)

            # If this is the first loop iteration, save the original line
            if orig_line is None:
                orig_line = statement.raw

            # Check if this command matches a macro and wasn't already processed to avoid an infinite loop
            if statement.command in self.macros and statement.command not in used_macros:
                used_macros.append(statement.command)
                try:
                    line = self._resolve_macro(statement)
                except MacroError as ex:
                    self.perror(ex)
                    raise EmptyStatement from None
            else:
                # No macro found or already processed. The statement is complete.
                break

        # Restore original 'raw' text if a macro was expanded
        if orig_line != statement.raw:
            statement_dict = statement.to_dict()
            statement_dict["raw"] = orig_line
            statement = Statement.from_dict(statement_dict)

        return statement

    def _resolve_macro(self, statement: Statement) -> str:
        """Resolve a macro and return the resulting string.

        :param statement: the parsed statement from the command line
        :return: the resolved macro string
        :raises KeyError: if its not a macro
        :raises MacroError: if the macro cannot be resolved (e.g. not enough args)
        """
        if statement.command not in self.macros:
            raise KeyError(f"{statement.command} is not a macro")

        macro = self.macros[statement.command]

        # Make sure enough arguments were passed in
        if len(statement.arg_list) < macro.minimum_arg_count:
            plural = "" if macro.minimum_arg_count == 1 else "s"
            raise MacroError(f"The macro '{statement.command}' expects at least {macro.minimum_arg_count} argument{plural}")

        # Resolve the arguments in reverse and read their values from statement.argv since those
        # are unquoted. Macro args should have been quoted when the macro was created.
        resolved = macro.value
        reverse_arg_list = sorted(macro.args, key=lambda ma: ma.start_index, reverse=True)

        for macro_arg in reverse_arg_list:
            if macro_arg.is_escaped:
                to_replace = "{{" + macro_arg.number_str + "}}"
                replacement = "{" + macro_arg.number_str + "}"
            else:
                to_replace = "{" + macro_arg.number_str + "}"
                replacement = statement.argv[int(macro_arg.number_str)]

            # Replace the occurrence at the recorded index instead of searching for the last
            # one. A replacement's text can contain what looks like another placeholder (such
            # as an unescaped one), which would fool a search and resolve the wrong instance.
            end_index = macro_arg.start_index + len(to_replace)
            resolved = resolved[: macro_arg.start_index] + replacement + resolved[end_index:]

        # Append extra arguments and use statement.arg_list since these arguments need their quotes preserved
        for stmt_arg in statement.arg_list[macro.minimum_arg_count :]:
            resolved += " " + stmt_arg

        # Restore any terminator, suffix, redirection, etc.
        return resolved + statement.post_command

    def _redirect_output(self, statement: Statement) -> utils.RedirectionSavedState:
        """Set up a command's output redirection for >, >>, and |.

        :param statement: a parsed statement from the user
        :return: the state to restore when the command finishes
        :raises RedirectionError: if an error occurs trying to pipe or redirect
        """
        # Prevent a new display from borrowing stdout until _redirecting is set.
        if self.allow_redirection and statement.redirector:
            with self._suspend_pager_display(close=False):
                return self._setup_redirection(statement)
        return self._setup_redirection(statement)

    def _setup_redirection(self, statement: Statement) -> utils.RedirectionSavedState:
        """Save the current streams and install the command's output destination."""
        import subprocess

        # Initialize the redirection saved state
        redir_saved_state = utils.RedirectionSavedState(self.stdout, self._cur_pipe_proc_reader, self._redirecting)

        # The ProcReader for this command
        cmd_pipe_proc_reader: utils.ProcReader | None = None

        if not self.allow_redirection:
            # Don't return since we set some state variables at the end of the function
            pass

        elif statement.redirector == constants.REDIRECTION_PIPE:
            # Isolate pipeline signals from cmd2. Terminal pipelines receive the foreground terminal; ProcReader relays their
            # job-control stops.
            kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                # Attempt to run the pipe process in the user's preferred shell instead of the default behavior of using sh.
                shell = os.environ.get("SHELL")
                if shell:
                    kwargs["executable"] = shell

            # Hand the pipe process the real terminal when there is one to inherit, since it
            # may be interactive. Otherwise capture its output so it can pass through a Python
            # stream, including the toolbar proxy which prints above the running display.
            pipe_stdout = (
                None
                if isinstance(self.stdout, utils.StdSim)  # type: ignore[unreachable]
                else command_toolbar.pipe_target(self.stdout)
            )
            pipe_stderr = None if isinstance(sys.stderr, utils.StdSim) else command_toolbar.pipe_target(sys.stderr)

            terminal_fd: int | None = None
            popen_command = statement.redirect_to
            if sys.platform != "win32":
                # Only a pipeline whose output goes to the terminal is the terminal's job. One nested in a command whose output
                # is piped, for instance, feeds that outer pipeline, whose consumer needs the terminal instead. Job control
                # installs signal handlers, which only the main thread may do. Otherwise, keep the pipeline in its own session
                # as before.
                if threading.current_thread() is threading.main_thread() and pipe_stdout is not None and pipe_stdout.isatty():
                    with contextlib.suppress(OSError, ValueError):
                        if os.tcgetpgrp(pipe_stdout.fileno()) == os.getpgrp():
                            terminal_fd = pipe_stdout.fileno()
                if terminal_fd is None:
                    kwargs["start_new_session"] = True
                else:
                    kwargs["process_group"] = 0

                    # A pager such as less sets its terminal modes as it starts, before it reads the pipe. It must own the
                    # terminal by then: a background tcsetattr() stops it with SIGTTOU, and on macOS that call fails with EINTR
                    # when the process is continued instead of being restarted. less ignores the failure and runs on a cooked
                    # terminal. So hold the pipeline in a POSIX sh until cmd2 has made its group the foreground one and sent a
                    # newline down the pipe. The read builtin takes no more than that line from a pipe. Then exec the user's
                    # shell as before.
                    import shlex

                    # The POSIX shell Popen() itself runs with shell=True
                    posix_shell = "/system/bin/sh" if hasattr(sys, "getandroidapilevel") else "/bin/sh"
                    user_shell = shlex.quote(kwargs.get("executable", posix_shell))
                    popen_command = f"read -r _ || exit 1; exec {user_shell} -c {shlex.quote(statement.redirect_to)}"
                    kwargs["executable"] = posix_shell

            with contextlib.ExitStack() as pipe_stack, contextlib.ExitStack() as setup_stack:
                # The toolbar can neither draw nor hold the keyboard while a pipe process owns the terminal, so step aside
                # until _restore_output() has reaped it. Entered first, the suspension ends last, once cmd2 has the terminal
                # back.
                if pipe_stdout is not None or pipe_stderr is not None:
                    pipe_stack.enter_context(self.suspend_bottom_toolbar())

                # The console stays UTF-8 from before the pipe process starts, since a program may read the code page once as
                # it starts, until _restore_output() has reaped it.
                pipe_stack.enter_context(utils._utf8_console())

                # Create a pipe with read and write sides
                read_fd, write_fd = os.pipe()

                # Open each side of the pipe. Both ends use UTF-8 rather than the locale's encoding, which cannot always
                # represent the non-ASCII that Rich routinely renders. On Windows, the console is UTF-8 too while the pipe
                # runs, for console programs such as more, which decode with its code page.
                subproc_stdin = open(read_fd, encoding="utf-8")  # noqa: SIM115
                new_stdout: TextIO = cast(TextIO, open(write_fd, "w", encoding="utf-8"))  # noqa: SIM115

                # Should cmd2 fail before the command can write to the pipe, close it. A pipeline held at its start gate then
                # reads EOF and exits.
                setup_stack.callback(new_stdout.close)
                # Only the child should own a read end, so close ours once the spawn is done, even if it failed. In
                # particular, a consumer exit must unblock a producer writing to a full pipe immediately.
                with (
                    subproc_stdin,
                    utils._session_leader_job_stops() if terminal_fd is not None else contextlib.nullcontext(),
                ):
                    proc = subprocess.Popen(  # noqa: S602
                        popen_command,
                        stdin=subproc_stdin,
                        stdout=subprocess.PIPE if pipe_stdout is None else pipe_stdout,
                        stderr=subprocess.PIPE if pipe_stderr is None else pipe_stderr,
                        shell=True,
                        **kwargs,
                    )
                cmd_pipe_proc_reader = utils.ProcReader(proc, self.stdout, sys.stderr, terminal_fd=terminal_fd)
                if terminal_fd is not None:
                    pipe_stack.enter_context(cmd_pipe_proc_reader._manage_terminal())

                # Popen was called with shell=True so the user can chain pipe commands and redirect their output
                # like: !ls -l | grep user | wc -l > out.txt. But this makes it difficult to know if the pipe process started
                # OK, since the shell itself always starts. Therefore, we will wait a short time and check if the pipe process
                # is still running.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    if terminal_fd is None:
                        proc.wait(0.2)
                    else:
                        # Open the start gate only once the pipeline owns the terminal.
                        with cmd_pipe_proc_reader._lend_terminal():
                            with contextlib.suppress(OSError):
                                os.write(new_stdout.fileno(), b"\n")
                            cmd_pipe_proc_reader._wait_for_exit(0.2)

                # Check if the pipe process already exited. Pass on what it wrote to a pipe, such as why it failed.
                if proc.returncode is not None:
                    cmd_pipe_proc_reader.wait()
                    if terminal_fd is not None:
                        import signal

                        # A Ctrl-C ends the pipeline and not cmd2, as the pipeline has the terminal
                        if proc.returncode in (-signal.SIGINT, 128 + signal.SIGINT):
                            self._raise_keyboard_interrupt()
                    raise RedirectionError(f"Pipe process exited with code {proc.returncode} before command could run")
                redir_saved_state.redirecting = True

                if terminal_fd is not None:
                    import io

                    pipe_fd = os.dup(new_stdout.fileno())
                    new_stdout.close()
                    new_stdout = io.TextIOWrapper(
                        io.BufferedWriter(
                            utils._PipelineWriter(
                                pipe_fd, cmd_pipe_proc_reader, interruptible=lambda: not self.sigint_protection
                            )
                        ),
                        encoding="utf-8",
                    )

                self._replace_stream(self, "stdout", new_stdout)
                setup_stack.pop_all()

                # Keep the toolbar suspended, the UTF-8 console and the pipeline's job control until _restore_output() reaps
                # the pipe process.
                redir_saved_state.pipe_context = pipe_stack.pop_all()

        elif statement.redirector in (constants.REDIRECTION_OVERWRITE, constants.REDIRECTION_APPEND):
            if statement.redirect_to:
                # redirecting to a file
                # statement.output can only contain REDIRECTION_APPEND or REDIRECTION_OUTPUT
                mode = "a" if statement.redirector == constants.REDIRECTION_APPEND else "w"
                try:
                    # Use line buffering. The encoding is explicit rather than the
                    # locale's: command output is rendered by Rich and routinely contains
                    # non-ASCII, so on a non-UTF-8 system -- a default Windows console,
                    # for instance -- redirection would otherwise fail and leave an empty
                    # file behind.
                    new_stdout = cast(
                        TextIO,
                        open(su.strip_quotes(statement.redirect_to), mode=mode, buffering=1, encoding="utf-8"),  # noqa: SIM115
                    )
                except OSError as ex:
                    raise RedirectionError("Failed to redirect output") from ex

                redir_saved_state.redirecting = True

                self._replace_stream(self, "stdout", new_stdout)

            else:
                # Redirecting to a paste buffer
                # we are going to direct output to a temporary file, then read it back in and
                # put it in the paste buffer later
                if not self.allow_clipboard:
                    raise RedirectionError("Clipboard access not allowed")

                # attempt to get the paste buffer, this forces pyperclip to go figure
                # out if it can actually interact with the paste buffer, and will throw exceptions
                # if it's not gonna work. That way we throw the exception before we go
                # run the command and queue up all the output. if this is going to fail,
                # no point opening up the temporary file
                current_paste_buffer = get_paste_buffer()
                # create a temporary file to store output
                new_stdout = cast(TextIO, tempfile.TemporaryFile(mode="w+", encoding="utf-8"))  # noqa: SIM115
                if statement.redirector == constants.REDIRECTION_APPEND:
                    # This comes before self.stdout is replaced, since it can fail
                    new_stdout.write(current_paste_buffer)
                    new_stdout.flush()
                redir_saved_state.redirecting = True

                self._replace_stream(self, "stdout", new_stdout)

        # These are updated regardless of whether the command redirected
        self._cur_pipe_proc_reader = cmd_pipe_proc_reader
        self._redirecting = redir_saved_state.redirecting or redir_saved_state.saved_redirecting

        return redir_saved_state

    def _restore_output(self, statement: Statement, saved_redir_state: utils.RedirectionSavedState) -> None:
        """Handle restoring state after output redirection.

        :param statement: Statement object which contains the parsed input from the user
        :param saved_redir_state: contains information needed to restore state data
        """
        # The UTF-8 console and the pipeline's job control end once its pipe process has been reaped, and then the toolbar
        # gets the terminal back.
        with contextlib.ExitStack() as pipe_stack:
            if saved_redir_state.pipe_context is not None:
                pipe_stack.callback(saved_redir_state.pipe_context.close)
                saved_redir_state.pipe_context = None

            try:
                if saved_redir_state.redirecting:
                    # Restore self.stdout first, so that a failure to end the redirection cannot leave it in place
                    redirected_stdout = self.stdout
                    self._replace_stream(self, "stdout", saved_redir_state.saved_self_stdout)
                    pipe_proc_reader = self._cur_pipe_proc_reader

                    # A terminal pipeline has the terminal before its consumer reads EOF, which may set its terminal modes as
                    # it does, and keeps it until it exits. Handing the terminal back then can fail, as after a hangup.
                    # The pipe process can take long to read what is left and to exit.
                    with (
                        pipe_proc_reader._lend_terminal() if pipe_proc_reader is not None else contextlib.nullcontext(),
                        self._display_protection.interruptible(),
                    ):
                        try:
                            # If we redirected output to the clipboard
                            if (
                                statement.redirector in (constants.REDIRECTION_OVERWRITE, constants.REDIRECTION_APPEND)
                                and not statement.redirect_to
                            ):
                                redirected_stdout.seek(0)
                                write_to_paste_buffer(redirected_stdout.read())
                        finally:
                            with contextlib.suppress(BrokenPipeError):
                                # Close the file or pipe that stdout was redirected to
                                redirected_stdout.close()

                        # Check if we need to wait for the process being piped to
                        if pipe_proc_reader is not None:
                            pipe_proc_reader.wait()
            finally:
                # These are restored regardless of whether the command redirected, or whether restoring it failed: a pipeline
                # left current would keep ppaged() from paging and send Ctrl-C to a process group that is gone.
                self._cur_pipe_proc_reader = saved_redir_state.saved_pipe_proc_reader
                self._redirecting = saved_redir_state.saved_redirecting

    def get_command_func(self, command: str) -> BoundCommandFunc[...] | None:
        """Get the bound command function for a command.

        :param command: the name of the command
        :return: the bound function implementing the command, or None if not found
        """
        command_func_name = constants.COMMAND_FUNC_PREFIX + command
        command_func = getattr(self, command_func_name, None)
        return cast(BoundCommandFunc[...], command_func) if callable(command_func) else None

    def get_command_category(self, func: BoundCommandFunc[...]) -> str:
        """Return the help category of a command.

        This is the heading which ``help`` lists the command under. It is, in this order:

        1. the category given to the command with [@with_category][cmd2.with_category] or
           [categorize()][cmd2.categorize]
        2. the ``DEFAULT_CATEGORY`` of the class which defines the command, which may be a
           [CommandSet][cmd2.CommandSet] or a class your application inherits from
        3. this application's own ``DEFAULT_CATEGORY``, when the defining class has none, as with a
           plain mixin

        :param func: the bound ``do_*`` method of the command, as returned by
                     [get_command_func()][cmd2.Cmd.get_command_func] for a command which is not
                     disabled. While a command is disabled, ``get_command_func()`` returns the
                     function which reports that, not the command's own.
        :return: the name of the category
        """
        # Check if the command function has a category.
        if hasattr(func, constants.COMMAND_ATTR_HELP_CATEGORY):
            category: str = getattr(func, constants.COMMAND_ATTR_HELP_CATEGORY)

        # Otherwise get the category from its defining class.
        else:
            defining_cls = get_defining_class(func)
            category = getattr(defining_cls, "DEFAULT_CATEGORY", self.DEFAULT_CATEGORY)

        return category

    def get_argparse_command_spec(self, func: BoundCommandFunc[...]) -> ArgparseCommandSpec | None:
        """Return the spec which an argparse decorator recorded for a command.

        [@with_argparser][cmd2.with_argparser] and [@with_annotated][cmd2.with_annotated] record
        the source of the command's parser and whether argparse is given the command's arguments
        with their quotes (``preserve_quotes``). The spec's fields cannot be reassigned. Its
        ``parser_source`` is shared by every application:

        - for ``@with_argparser``, the parser or the factory which the decorator was given
        - for ``@with_annotated``, a factory which cmd2 made from the command's type hints, not the
          command's function

        The parser which this application's command uses is ``self.command_parsers.get(func)``, and
        is the one to change.

        :param func: the bound ``do_*`` method of the command, as returned by
                     [get_command_func()][cmd2.Cmd.get_command_func]. While a command is disabled,
                     the function which stands in for it carries its spec.
        :return: the command's spec, or None for a command which neither decorator made, such as one
                 made with [@with_argument_list][cmd2.with_argument_list]
        """
        spec: ArgparseCommandSpec | None = getattr(func, constants.ARGPARSE_COMMAND_ATTR_SPEC, None)
        return spec

    def onecmd(self, statement: Statement | str, *, add_to_history: bool = True) -> bool:
        """Execute the actual do_* method for a command.

        If the command provided doesn't exist, then it executes default() instead.

        :param statement: intended to be a Statement instance parsed command from the input stream, alternative
                          acceptance of a str is present only for backward compatibility with cmd
        :param add_to_history: If True, then add this command to history. Defaults to True.
        :return: a flag indicating whether the interpretation of commands should stop
        """
        # For backwards compatibility with cmd, allow a str to be passed in
        if not isinstance(statement, Statement):
            statement = self._input_line_to_statement(statement)

        command_func = self.get_command_func(statement.command)
        if command_func:
            # Check to see if this command should be stored in history
            if (
                statement.command not in self.exclude_from_history
                and statement.command not in self.disabled_commands
                and add_to_history
            ):
                self.history.append(statement)

            try:
                self.current_command = statement
                stop = command_func(statement)
            finally:
                self.current_command = None

        else:
            stop = self.default(statement)

        return stop if stop is not None else False

    def default(self, statement: Statement) -> bool | None:
        """Execute when the command given isn't a recognized command implemented by a do_* method.

        :param statement: Statement object with parsed input
        """
        err_msg = self.default_error.format(statement.command)
        if self.suggest_similar_command and (suggested_command := self._suggest_similar_command(statement.command)):
            err_msg += f"\n{self.default_suggestion_message.format(suggested_command)}"

        self.perror(err_msg, style=None)
        return None

    def completedefault(self, *_ignored: Sequence[str]) -> Completions:
        """Call to complete an input line when no command-specific complete_*() method is available.

        This method is only called for non-argparse-based commands.

        By default, it returns a Completions object with no matches.
        """
        return Completions()

    def _suggest_similar_command(self, command: str) -> str | None:
        return suggest_similar(command, self.get_visible_commands())

    @staticmethod
    def _is_tty_session(session: PromptSession[str]) -> bool:
        """Determine if the session supports full terminal interactions.

        Returns True if the session is attached to a real TTY or a virtual
        terminal (like PipeInput in tests). Returns False if the session is
        running in a headless environment (DummyInput).
        """
        # Validate against the session's assigned input driver rather than sys.stdin.
        # This respects the fallback logic in _create_main_session() and allows unit
        # tests to inject PipeInput for programmatic interaction even if paired with
        # a DummyOutput.
        return not isinstance(session.input, DummyInput)

    @staticmethod
    def _is_dumb_terminal_session(session: PromptSession[str]) -> bool:
        """Determine if prompt-toolkit draws the session's prompt as it does for a dumb terminal.

        It then draws a plain prompt, without moving the cursor, and leaves out the bottom toolbar. It does so where
        TERM names a dumb terminal, such as Emacs's shell mode, and the session was given no output of its own, which
        is how cmd2 makes one whose stdout is sys.stdout. Such a terminal cannot follow what a display of cmd2's own
        would draw either.
        """
        # PromptSession.prompt() makes the same test, of an attribute which it has no public name for.
        return session._output is None and is_dumb_terminal()

    def _read_raw_input(
        self,
        prompt: Callable[[], ANSI | str] | ANSI | str,
        session: PromptSession[str],
        **prompt_kwargs: Any,
    ) -> str:
        """Execute the low-level input read from either a terminal or a redirected stream.

        If input is coming from a TTY, it uses `prompt_toolkit` to render a
        UI with completion and `patch_stdout` protection. Otherwise it performs
        a direct line read from `stdin`.

        The command display is stopped either way, but only some prompts give the terminal
        away with it. The main prompt is the one the reservation exists for: it renders
        through the reserved output, and the toolbar has to still be there while the user is
        typing. Managed nested prompts on the same terminal borrow that reservation with
        their own bridge after the command input reader stops. Other terminals and prompts
        inside an external handoff retain the exclusive-terminal path.

        :param prompt: the prompt text or a callable that returns the prompt.
        :param session: the PromptSession instance to use for reading.
        :param prompt_kwargs: additional arguments passed directly to session.prompt().
        :return: the stripped input string.
        :raises EOFError: if the input stream is closed or the user signals EOF (e.g., Ctrl+D)
        """
        reserved = self._reserved_toolbar
        owns_the_reservation = session is self.main_session or (reserved is not None and reserved.can_manage(session))
        with self._quiesce_bottom_toolbar() if owns_the_reservation else self.suspend_bottom_toolbar():
            if owns_the_reservation and reserved is not None and self._begin_prompt_above_reserved_rows(reserved):
                with reserved.prompt_session(session):
                    return self._read_raw_input_now(prompt, session, **prompt_kwargs)
            return self._read_raw_input_now(prompt, session, **prompt_kwargs)

    def _read_raw_input_now(
        self,
        prompt: Callable[[], ANSI | str] | ANSI | str,
        session: PromptSession[str],
        **prompt_kwargs: Any,
    ) -> str:
        """Read one line, with the display already stopped by the caller.

        :param prompt: the prompt text or a callable that returns the prompt.
        :param session: the PromptSession instance to use for reading.
        :param prompt_kwargs: additional arguments passed directly to session.prompt().
        :return: the input string with all trailing new lines removed.
        :raises EOFError: if the input stream is closed or the user signals EOF (e.g., Ctrl+D)
        """
        # Check if the session is configured for interactive terminal use.
        if self._is_tty_session(session):
            if not callable(prompt):
                prompt = pt_filter_style(prompt)

            try:
                with patch_stdout():
                    try:
                        # Set this session as the active one for UI/completion logic.
                        self.active_session = session

                        # The buffer ends in a newline when a session without a key binding for a
                        # paste was given one which ends that way. Remove it, as is done for a line
                        # read from a stream below.
                        return session.prompt(prompt, **prompt_kwargs).rstrip("\r\n")
                    finally:
                        # Revert back to the main session.
                        self.active_session = self.main_session
            finally:
                # Write any title whose callback the prompt's event loop didn't run. Do this after patch_stdout()
                # exits so the write can't race with its writer thread on the same output.
                self._flush_pending_window_title_quietly()

        # We're not at a terminal, so we're likely reading from a file or a pipe.
        prompt_obj = prompt if isinstance(prompt, (ANSI, str)) else prompt()
        prompt_str = prompt_obj.value if isinstance(prompt_obj, ANSI) else prompt_obj

        # If this is an interactive pipe, then display the prompt first
        if self.interactive_pipe:
            self.poutput(prompt_str, end="")
            self.stdout.flush()

        # Wait for the next line of input
        line = self.stdin.readline()

        # If the stream is empty, we've reached the end of the input.
        if not line:
            raise EOFError

        # If not interactive and echo is on, we want the output to simulate a
        # live session. Print the prompt and the command so they appear in the
        # output stream before the results.
        if not self.interactive_pipe and self.echo:
            end = "" if line.endswith("\n") else "\n"

            self.poutput(f"{prompt_str}{line}", end=end)

        return line.rstrip("\r\n")

    def _resolve_completer(
        self,
        preserve_quotes: bool = False,
        choices: Iterable[Any] | None = None,
        choices_provider: UnboundChoicesProvider[CmdOrSetT] | None = None,
        completer: UnboundCompleter[CmdOrSetT] | None = None,
        parser: Cmd2ArgumentParser | None = None,
    ) -> Completer:
        """Determine the appropriate completer based on provided arguments."""
        # argparse iterates choices while adding the argument, which would use up a one-shot iterator
        # before completion ever sees it. Copy such iterables into a tuple as Settable does.
        if choices is not None and not isinstance(choices, Container):
            choices = tuple(choices)

        if not any((parser, choices, choices_provider, completer)):
            return DummyCompleter()

        if parser and any((choices, choices_provider, completer)):
            err_msg = "None of the following parameters can be used alongside a parser:\nchoices, choices_provider, completer"
            raise ValueError(err_msg)

        if parser is None:
            parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(add_help=False)
            parser.add_argument(
                "arg",
                suppress_tab_hint=True,
                choices=choices,
                choices_provider=choices_provider,
                completer=completer,
            )

        settings = utils.CustomCompletionSettings(parser, preserve_quotes=preserve_quotes)
        return Cmd2Completer(self, custom_settings=settings)

    def read_input(
        self,
        prompt: str = "",
        *,
        history: Sequence[str] | None = None,
        preserve_quotes: bool = False,
        choices: Iterable[Any] | None = None,
        choices_provider: UnboundChoicesProvider[CmdOrSetT] | None = None,
        completer: UnboundCompleter[CmdOrSetT] | None = None,
        parser: Cmd2ArgumentParser | None = None,
    ) -> str:
        """Read a line of input with optional completion and history.

        :param prompt: prompt to display to user
        :param history: optional Sequence of strings to use for up-arrow history. The passed in history
                        will not be edited. It is the caller's responsibility to add the returned input
                        to history if desired. Defaults to None.
        :param preserve_quotes: if True, then quoted tokens will keep their quotes when processed by
                                ArgparseCompleter. This is helpful in cases when you're completing
                                flag-like tokens (e.g. -o, --option) and you don't want them to be
                                treated as argparse flags when quoted. Set this to True if you plan
                                on passing the string to argparse with the tokens still quoted.

        A maximum of one of these should be provided:
        :param choices: iterable of accepted values for single argument. Non-container iterables are copied
                        into a tuple when read_input() is called.
        :param choices_provider: function that provides choices for single argument
        :param completer: completion function that provides choices for single argument
        :param parser: an argument parser which supports the completion of multiple arguments
        :return: the line read from stdin with all trailing new lines removed
        :raises EOFError: if the input stream is closed or the user signals EOF (e.g., Ctrl+D)
        :raises Exception: any other exceptions raised by prompt()
        """
        completer_to_use = self._resolve_completer(
            preserve_quotes=preserve_quotes,
            choices=choices,
            choices_provider=choices_provider,
            completer=completer,
            parser=parser,
        )

        temp_session: PromptSession[str] = PromptSession(
            auto_suggest=self.main_session.auto_suggest,
            bottom_toolbar=self.main_session.bottom_toolbar,
            color_depth=self.main_session.color_depth,
            complete_style=self.main_session.complete_style,
            complete_in_thread=self.main_session.complete_in_thread,
            complete_while_typing=self.main_session.complete_while_typing,
            completer=completer_to_use,
            enable_suspend=self.main_session.enable_suspend,
            history=InMemoryHistory(history) if history is not None else InMemoryHistory(),
            key_bindings=self.main_session.key_bindings,
            input=self.main_session.input,
            output=self.main_session.output,
            refresh_interval=self.main_session.refresh_interval,
            style=self.main_session.style,
        )

        return self._read_raw_input(prompt, temp_session)

    def read_secret(
        self,
        prompt: str = "",
    ) -> str:
        """Read a secret from stdin without displaying the value on the screen.

        A pasted secret is taken as one value. If the paste ends in a new line, it also submits the
        secret, as pressing Enter does. New lines before and after the pasted text are dropped, and
        any inside it are kept, so a secret of several lines such as a private key can be pasted.

        :param prompt: prompt to display to user
        :return: the secret read from stdin with all trailing new lines removed
        :raises EOFError: if the input stream is closed or the user signals EOF (e.g., Ctrl+D)
        :raises Exception: any other exceptions raised by prompt()
        """
        key_bindings = KeyBindings()

        @key_bindings.add(Keys.BracketedPaste)
        def _handle_secret_paste(event: KeyPressEvent) -> None:
            """Insert a pasted secret as one value and submit it if the paste ends in a newline.

            The main prompt's paste handler isn't used here. It turns every pasted newline into Enter,
            so the first one would submit the secret and the rest of the paste would be typed, in
            clear text, into whichever prompt runs next. Nothing of a secret may outlive this prompt,
            so the whole paste goes into the buffer and Enter is never fed to the key processor.
            """
            # Terminals send a pasted newline as "\r", and some as "\r\n".
            data = event.data.replace("\r\n", "\n").replace("\r", "\n")

            # Newlines before and after the secret come from how it was copied and aren't part of it.
            # Those inside it are, as in a private key, and they stay.
            event.current_buffer.insert_text(data.strip("\n"))

            # A newline at the end of the paste stands for Enter. Without one, wait for the user.
            if data.endswith("\n"):
                event.current_buffer.validate_and_handle()

        temp_session: PromptSession[str] = PromptSession(
            bottom_toolbar=self.main_session.bottom_toolbar,
            color_depth=self.main_session.color_depth,
            enable_suspend=self.main_session.enable_suspend,
            input=self.main_session.input,
            key_bindings=key_bindings,
            output=self.main_session.output,
            refresh_interval=self.main_session.refresh_interval,
            style=self.main_session.style,
        )

        return self._read_raw_input(prompt, temp_session, is_password=True)

    def _process_alerts(self) -> None:
        """Background worker that processes queued alerts and dynamic prompt updates."""
        while True:
            with self._alert_condition:
                # Wait until we have alerts and are allowed to display them, or shutdown is signaled.
                self._alert_condition.wait_for(
                    lambda: (len(self._alert_queue) > 0 and self._alert_allowed) or self._alert_shutdown
                )

                # Shutdown immediately even if we have alerts.
                if self._alert_shutdown:
                    break

                # Hold the condition lock while printing to block command execution. This
                # prevents async alerts from printing once a command starts.

                # Print all alerts at once to reduce flicker.
                console = self._get_core_print_console(
                    file=self.stdout,
                    emoji=False,
                    markup=False,
                    highlight=False,
                )

                with console.capture() as capture:
                    for alert in self._alert_queue:
                        if alert.msg is not None:
                            console.print(alert.msg, soft_wrap=alert.soft_wrap)

                alert_text = capture.get()

                # Find the latest prompt update among all pending alerts.
                latest_prompt = None
                for alert in reversed(self._alert_queue):
                    if (
                        alert.prompt is not None
                        and alert.prompt != self.prompt
                        and alert.timestamp > self._alert_prompt_timestamp
                    ):
                        latest_prompt = alert.prompt
                        self._alert_prompt_timestamp = alert.timestamp
                        break

                # Clear the alerts
                self._alert_queue.clear()

                if latest_prompt is not None:
                    # Update prompt so patch_stdout() or get_app().invalidate() can redraw it.
                    self.prompt = latest_prompt

                if alert_text:
                    # Print the alert messages above the prompt.
                    with patch_stdout():
                        print_formatted_text(ANSI(alert_text), end="")

                elif latest_prompt is not None:
                    # Refresh UI immediately to show the new prompt
                    get_app().invalidate()

    def _read_command_line(self, prompt: str) -> str:
        """Read the next command line from the input stream.

        :param prompt: prompt to display to user
        :return: the line read from stdin with all trailing new lines removed
        :raises EOFError: if the input stream is closed or the user signals EOF (e.g., Ctrl+D)
        :raises Exception: any other exceptions raised by prompt()
        """

        # Use dynamic prompt if the prompt matches self.prompt
        def get_prompt() -> str | ANSI:
            return pt_filter_style(self.prompt)

        prompt_to_use: Callable[[], ANSI | str] | ANSI | str = ANSI(prompt)
        if prompt == self.prompt:
            prompt_to_use = get_prompt

        def _pre_prompt() -> None:
            """Run standard pre-prompt processing and activate the background alerter."""
            # Record prompt start time so any async prompt updates queued during
            # pre_prompt() are considered current.
            self._alert_prompt_timestamp = time.monotonic()
            self.pre_prompt()
            if self._mcp is not None:
                self._mcp._mcp_rebuild()

            # Start alerter thread if it's not already running.
            if self._alert_thread is None or not self._alert_thread.is_alive():
                self._alert_allowed = False
                self._alert_shutdown = False
                self._alert_thread = threading.Thread(target=self._process_alerts, daemon=True)
                self._alert_thread.start()

            # Allow alerts to be printed now that we are at a prompt.
            with self._alert_condition:
                self._alert_allowed = True
                self._alert_condition.notify_all()

        try:
            return self._read_raw_input(
                prompt=prompt_to_use,
                session=self.main_session,
                pre_run=_pre_prompt,
            )
        finally:
            # Ensure no alerts print while not at a prompt.
            with self._alert_condition:
                self._alert_allowed = False

    def _cmdloop(self) -> None:
        """Repeatedly issue a prompt, accept input, parse it, and dispatch to appropriate commands.

        Parse an initial prefix off the received input and dispatch to action methods, passing them
        the remainder of the line as argument.

        This serves the same role as cmd.cmdloop().
        """
        try:
            # Run startup commands. With reserved rows the first prompt deletes the row which the cursor is on, and the
            # shell, a preloop hook or the application may have left a line unfinished there. A command display finds out as
            # it starts, so there is one even without commands to run.
            if self._startup_commands or self._reserved_toolbar is not None:
                with self._command_toolbar_context():
                    stop = self.runcmds_plus_hooks(self._startup_commands)
            else:
                stop = False
            self._startup_commands.clear()

            while not stop:
                if not self._await_terminal_ownership():
                    break

                # Get commands from user
                try:
                    line = self._read_command_line(self.prompt)
                except KeyboardInterrupt:
                    self.poutput("^C")
                    line = ""
                except EOFError:
                    line = "_eof"

                # Run the command along with all associated pre and post hooks
                with self._command_toolbar_context():
                    stop = self.onecmd_plus_hooks(line)
        finally:
            with self.sigint_protection:
                # Shut down the alert thread.
                if self._alert_thread is not None:
                    with self._alert_condition:
                        self._alert_shutdown = True
                        self._alert_condition.notify_all()

                    # The thread is event-driven and stays suspended until notified.
                    # We join with a 1 second timeout as a safety measure. If it hangs,
                    # the daemon status allows the OS to reap it on exit.
                    self._alert_thread.join(timeout=1.0)
                    self._alert_thread = None

    #############################################################
    # Parsers and functions for alias command and subcommands
    #############################################################

    # Top-level parser for alias
    @staticmethod
    def _build_alias_parser() -> Cmd2ArgumentParser:
        alias_description = Text.assemble(
            "Manage aliases.",
            "\n\n",
            "An alias is a command that enables replacement of a word by another string.",
        )
        alias_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=alias_description)
        alias_parser.epilog = TextGroup(  # ty: ignore[invalid-assignment]
            "See Also",
            "macro",
        )
        alias_parser.add_subparsers(title="subcommands", metavar="SUBCOMMAND", required=True)

        return alias_parser

    # Preserve quotes since we are passing strings to other commands
    @with_argparser(_build_alias_parser, preserve_quotes=True)
    def do_alias(self, args: argparse.Namespace) -> None:
        """Manage aliases."""
        # Call function for whatever subcommand was selected
        args.cmd2_subcommand_func(args)

    # alias -> create
    @classmethod
    def _build_alias_create_parser(cls) -> Cmd2ArgumentParser:
        alias_create_description = "Create or overwrite an alias."
        alias_create_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=alias_create_description)

        # Add Notes epilog
        alias_create_notes = Text.assemble(
            "If you want to use redirection, pipes, or terminators in the value of the alias, then quote them.",
            "\n\n",
            ('    alias create save_results print_results ">" out.txt\n', Cmd2Style.COMMAND_LINE),
            "\n\n",
            (
                "Since aliases are resolved during parsing, completion will function as it would "
                "for the actual command the alias resolves to."
            ),
        )
        alias_create_parser.epilog = TextGroup("Notes", alias_create_notes)  # ty: ignore[invalid-assignment]

        # Add arguments
        alias_create_parser.add_argument("name", help="name of this alias")
        alias_create_parser.add_argument(
            "command",
            help="command, alias, or macro to run",
            choices_provider=cls._get_commands_aliases_and_macros_choices,
        )
        alias_create_parser.add_argument(
            "command_args",
            nargs=argparse.REMAINDER,
            help="arguments to pass to command",
            completer=cls.path_complete,
        )

        return alias_create_parser

    @as_subcommand_to("alias", "create", _build_alias_create_parser, help="create or overwrite an alias")
    def _alias_create(self, args: argparse.Namespace) -> None:
        """Create or overwrite an alias."""
        self.last_result = False

        # Validate the alias name
        valid, errmsg = self.statement_parser.is_valid_command(args.name)
        if not valid:
            self.perror(f"Invalid alias name: {errmsg}")
            return

        if args.name in self.get_all_commands():
            self.perror("Alias cannot have the same name as a command")
            return

        if args.name in self.macros:
            self.perror("Alias cannot have the same name as a macro")
            return

        # Unquote redirection and terminator tokens
        tokens_to_unquote = (*constants.REDIRECTION_TOKENS, *self.statement_parser.terminators)
        utils.unquote_specific_tokens(args.command_args, tokens_to_unquote)

        # Build the alias value string
        value = args.command
        if args.command_args:
            value += " " + " ".join(args.command_args)

        # Set the alias
        result = "overwritten" if args.name in self.aliases else "created"
        self.pfeedback(f"Alias '{args.name}' {result}")

        self.aliases[args.name] = value
        self.last_result = True

    # alias -> delete
    @classmethod
    def _build_alias_delete_parser(cls) -> Cmd2ArgumentParser:
        alias_delete_description = "Delete specified aliases or all aliases if --all is used."

        alias_delete_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=alias_delete_description)
        alias_delete_parser.add_argument("-a", "--all", action="store_true", help="delete all aliases")
        alias_delete_parser.add_argument(
            "names",
            nargs=argparse.ZERO_OR_MORE,
            help="alias(es) to delete",
            choices_provider=cls._get_alias_choices,
            table_columns=["Value"],
        )

        return alias_delete_parser

    @as_subcommand_to("alias", "delete", _build_alias_delete_parser, help="delete aliases")
    def _alias_delete(self, args: argparse.Namespace) -> None:
        """Delete aliases."""
        self.last_result = True

        if args.all:
            self.aliases.clear()
            self.pfeedback("All aliases deleted")
        elif not args.names:
            self.perror("Either --all or alias name(s) must be specified")
            self.last_result = False
        else:
            for cur_name in utils.remove_duplicates(args.names):
                if cur_name in self.aliases:
                    del self.aliases[cur_name]
                    self.pfeedback(f"Alias '{cur_name}' deleted")
                else:
                    self.perror(f"Alias '{cur_name}' does not exist")

    # alias -> list
    @classmethod
    def _build_alias_list_parser(cls) -> Cmd2ArgumentParser:
        alias_list_description = Text.assemble(
            (
                "List specified aliases in a reusable form that can be saved to a startup "
                "script to preserve aliases across sessions."
            ),
            "\n\n",
            "Without arguments, all aliases will be listed.",
        )

        alias_list_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=alias_list_description)
        alias_list_parser.add_argument(
            "names",
            nargs=argparse.ZERO_OR_MORE,
            help="alias(es) to list",
            choices_provider=cls._get_alias_choices,
            table_columns=["Value"],
        )

        return alias_list_parser

    @as_subcommand_to("alias", "list", _build_alias_list_parser, help="list aliases")
    def _alias_list(self, args: argparse.Namespace) -> None:
        """List some or all aliases as 'alias create' commands."""
        self.last_result = {}  # dict[alias_name, alias_value]

        tokens_to_quote = (*constants.REDIRECTION_TOKENS, *self.statement_parser.terminators)

        to_list = (
            utils.remove_duplicates(args.names)
            if args.names
            else sorted(
                self.aliases,
                key=utils.DEFAULT_STR_SORT_KEY,
            )
        )

        not_found: list[str] = []
        for name in to_list:
            if name not in self.aliases:
                not_found.append(name)
                continue

            # Quote redirection and terminator tokens for the 'alias create' command
            tokens = shlex_split(self.aliases[name])
            command = tokens[0]
            command_args = tokens[1:]
            utils.quote_specific_tokens(command_args, tokens_to_quote)

            val = command
            if command_args:
                val += " " + " ".join(command_args)

            self.poutput(f"alias create {name} {val}")
            self.last_result[name] = val

        for name in not_found:
            self.perror(f"Alias '{name}' not found")

    #############################################################
    # Parsers and functions for macro command and subcommands
    #############################################################

    def macro_arg_complete(
        self,
        text: str,
        line: str,
        begidx: int,
        endidx: int,
    ) -> Completions:
        """Completes arguments to a macro.

        Its default behavior is to call path_complete, but you can override this as needed.

        :param text: the string prefix we are attempting to match (all matches must begin with it)
        :param line: the current input line with leading whitespace removed
        :param begidx: the beginning index of the prefix text
        :param endidx: the ending index of the prefix text
        :return: a Completions object
        """
        return self.path_complete(text, line, begidx, endidx)

    # Top-level parser for macro
    @staticmethod
    def _build_macro_parser() -> Cmd2ArgumentParser:
        macro_description = Text.assemble(
            "Manage macros.",
            "\n\n",
            "A macro is similar to an alias, but it can contain argument placeholders.",
        )
        macro_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=macro_description)
        macro_parser.epilog = TextGroup(  # ty: ignore[invalid-assignment]
            "See Also",
            "alias",
        )
        macro_parser.add_subparsers(title="subcommands", metavar="SUBCOMMAND", required=True)

        return macro_parser

    # Preserve quotes since we are passing strings to other commands
    @with_argparser(_build_macro_parser, preserve_quotes=True)
    def do_macro(self, args: argparse.Namespace) -> None:
        """Manage macros."""
        # Call function for whatever subcommand was selected
        args.cmd2_subcommand_func(args)

    # macro -> create
    @classmethod
    def _build_macro_create_parser(cls) -> Cmd2ArgumentParser:
        macro_create_description = Text.assemble(
            "Create or overwrite a macro.",
            "\n\n",
            "A macro is similar to an alias, but it can contain argument placeholders.",
            "\n\n",
            "Arguments are expressed when creating a macro using {#} notation where {1} means the first argument.",
            "\n\n",
            "The following creates a macro called my_macro that expects two arguments:",
            "\n\n",
            ("    macro create my_macro make_dinner --meat {1} --veggie {2}", Cmd2Style.COMMAND_LINE),
            "\n\n",
            "When the macro is called, the provided arguments are resolved and the assembled command is run. For example:",
            "\n\n",
            ("    my_macro beef broccoli", Cmd2Style.COMMAND_LINE),
            (" ─> ", Style(bold=True)),
            ("make_dinner --meat beef --veggie broccoli", Cmd2Style.COMMAND_LINE),
        )
        macro_create_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=macro_create_description)

        # Add Notes epilog
        macro_create_notes = Text.assemble(
            "To use the literal string {1} in your command, escape it this way: {{1}}.",
            "\n\n",
            "Extra arguments passed to a macro are appended to resolved command.",
            "\n\n",
            (
                "An argument number can be repeated in a macro. In the following example the "
                "first argument will populate both {1} instances."
            ),
            "\n\n",
            ("    macro create ft file_taxes -p {1} -q {2} -r {1}", Cmd2Style.COMMAND_LINE),
            "\n\n",
            "To quote an argument in the resolved command, quote it during creation.",
            "\n\n",
            ('    macro create backup !cp "{1}" "{1}.orig"', Cmd2Style.COMMAND_LINE),
            "\n\n",
            "If you want to use redirection, pipes, or terminators in the value of the macro, then quote them.",
            "\n\n",
            ('    macro create show_results print_results -type {1} "|" less', Cmd2Style.COMMAND_LINE),
            "\n\n",
            (
                "Since macros don't resolve until after you press Enter, their arguments complete as paths. "
                "This default behavior changes if custom completion for macro arguments has been implemented."
            ),
        )
        macro_create_parser.epilog = TextGroup("Notes", macro_create_notes)  # ty: ignore[invalid-assignment]

        # Add arguments
        macro_create_parser.add_argument("name", help="name of this macro")
        macro_create_parser.add_argument(
            "command",
            help="command, alias, or macro to run",
            choices_provider=cls._get_commands_aliases_and_macros_choices,
        )
        macro_create_parser.add_argument(
            "command_args",
            nargs=argparse.REMAINDER,
            help="arguments to pass to command",
            completer=cls.path_complete,
        )

        return macro_create_parser

    @as_subcommand_to("macro", "create", _build_macro_create_parser, help="create or overwrite a macro")
    def _macro_create(self, args: argparse.Namespace) -> None:
        """Create or overwrite a macro."""
        self.last_result = False

        # Validate the macro name
        valid, errmsg = self.statement_parser.is_valid_command(args.name)
        if not valid:
            self.perror(f"Invalid macro name: {errmsg}")
            return

        if args.name in self.get_all_commands():
            self.perror("Macro cannot have the same name as a command")
            return

        if args.name in self.aliases:
            self.perror("Macro cannot have the same name as an alias")
            return

        # Unquote redirection and terminator tokens
        tokens_to_unquote = (*constants.REDIRECTION_TOKENS, *self.statement_parser.terminators)
        utils.unquote_specific_tokens(args.command_args, tokens_to_unquote)

        # Build the macro value string
        value = args.command
        if args.command_args:
            value += " " + " ".join(args.command_args)

        # Find all normal arguments
        macro_args = []
        normal_matches = re.finditer(MacroArg.macro_normal_arg_pattern, value)
        max_arg_num = 0
        arg_nums = set()

        try:
            while True:
                cur_match = normal_matches.__next__()

                # Get the number string between the braces
                cur_num_str = re.findall(MacroArg.digit_pattern, cur_match.group())[0]
                cur_num = int(cur_num_str)
                if cur_num < 1:
                    self.perror("Argument numbers must be greater than 0")
                    return

                arg_nums.add(cur_num)
                max_arg_num = max(max_arg_num, cur_num)

                macro_args.append(MacroArg(start_index=cur_match.start(), number_str=cur_num_str, is_escaped=False))
        except StopIteration:
            pass

        # Make sure the argument numbers are continuous
        if len(arg_nums) != max_arg_num:
            self.perror(f"Not all numbers between 1 and {max_arg_num} are present in the argument placeholders")
            return

        # Find all escaped arguments
        escaped_matches = re.finditer(MacroArg.macro_escaped_arg_pattern, value)

        try:
            while True:
                cur_match = escaped_matches.__next__()

                # Get the number string between the braces
                cur_num_str = re.findall(MacroArg.digit_pattern, cur_match.group())[0]

                macro_args.append(MacroArg(start_index=cur_match.start(), number_str=cur_num_str, is_escaped=True))
        except StopIteration:
            pass

        # Set the macro
        result = "overwritten" if args.name in self.macros else "created"
        self.pfeedback(f"Macro '{args.name}' {result}")

        self.macros[args.name] = Macro(name=args.name, value=value, minimum_arg_count=max_arg_num, args=macro_args)
        self.last_result = True

    # macro -> delete
    @classmethod
    def _build_macro_delete_parser(cls) -> Cmd2ArgumentParser:
        macro_delete_description = "Delete specified macros or all macros if --all is used."

        macro_delete_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=macro_delete_description)
        macro_delete_parser.add_argument("-a", "--all", action="store_true", help="delete all macros")
        macro_delete_parser.add_argument(
            "names",
            nargs=argparse.ZERO_OR_MORE,
            help="macro(s) to delete",
            choices_provider=cls._get_macro_choices,
            table_columns=["Value"],
        )

        return macro_delete_parser

    @as_subcommand_to("macro", "delete", _build_macro_delete_parser, help="delete macros")
    def _macro_delete(self, args: argparse.Namespace) -> None:
        """Delete macros."""
        self.last_result = True

        if args.all:
            self.macros.clear()
            self.pfeedback("All macros deleted")
        elif not args.names:
            self.perror("Either --all or macro name(s) must be specified")
            self.last_result = False
        else:
            for cur_name in utils.remove_duplicates(args.names):
                if cur_name in self.macros:
                    del self.macros[cur_name]
                    self.pfeedback(f"Macro '{cur_name}' deleted")
                else:
                    self.perror(f"Macro '{cur_name}' does not exist")

    # macro -> list
    @classmethod
    def _build_macro_list_parser(cls) -> Cmd2ArgumentParser:
        macro_list_description = Text.assemble(
            (
                "List specified macros in a reusable form that can be saved to a startup script "
                "to preserve macros across sessions."
            ),
            "\n\n",
            "Without arguments, all macros will be listed.",
        )

        macro_list_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=macro_list_description)
        macro_list_parser.add_argument(
            "names",
            nargs=argparse.ZERO_OR_MORE,
            help="macro(s) to list",
            choices_provider=cls._get_macro_choices,
            table_columns=["Value"],
        )

        return macro_list_parser

    @as_subcommand_to("macro", "list", _build_macro_list_parser, help="list macros")
    def _macro_list(self, args: argparse.Namespace) -> None:
        """List macros."""
        self.last_result = {}  # dict[macro_name, macro_value]

        tokens_to_quote = (*constants.REDIRECTION_TOKENS, *self.statement_parser.terminators)

        to_list = (
            utils.remove_duplicates(args.names)
            if args.names
            else sorted(
                self.macros,
                key=utils.DEFAULT_STR_SORT_KEY,
            )
        )

        not_found: list[str] = []
        for name in to_list:
            if name not in self.macros:
                not_found.append(name)
                continue

            # Quote redirection and terminator tokens for the 'macro create' command
            tokens = shlex_split(self.macros[name].value)
            command = tokens[0]
            command_args = tokens[1:]
            utils.quote_specific_tokens(command_args, tokens_to_quote)

            val = command
            if command_args:
                val += " " + " ".join(command_args)

            self.poutput(f"macro create {name} {val}")
            self.last_result[name] = val

        for name in not_found:
            self.perror(f"Macro '{name}' not found")

    def complete_help_command(self, text: str, line: str, begidx: int, endidx: int) -> Completions:
        """Completes the command argument of help."""
        # Complete token against topics and visible commands
        topics = set(self.get_help_topics())
        visible_commands = set(self.get_visible_commands())
        strs_to_match = list(topics | visible_commands)
        return self.basic_complete(text, line, begidx, endidx, strs_to_match)

    def complete_help_subcommands(
        self, text: str, line: str, begidx: int, endidx: int, arg_tokens: Mapping[str, Sequence[str]]
    ) -> Completions:
        """Completes the subcommands argument of help."""
        # Make sure we have a command whose subcommands we will complete
        command = arg_tokens["command"][0]
        if not command:
            return Completions()

        # Check if this command uses argparse
        if (command_func := self.get_command_func(command)) is None or (
            parser := self.command_parsers.get(command_func)
        ) is None:
            return Completions()

        completer = parser.completer_class(parser, self)
        return completer.complete_subcommand_help(text, line, begidx, endidx, arg_tokens["subcommands"])

    def _build_command_info(self) -> tuple[dict[str, list[str]], list[str]]:
        """Categorizes and sorts visible commands and help topics for display.

        :return: tuple containing:
                  - dictionary mapping category names to lists of command names
                  - list of help topic names that are not also commands
        """
        # Get a sorted list of help topics
        help_topics = sorted(self.get_help_topics(), key=utils.DEFAULT_STR_SORT_KEY)

        # Get a sorted list of visible command names
        visible_commands = sorted(self.get_visible_commands(), key=utils.DEFAULT_STR_SORT_KEY)
        cmds_cats: dict[str, list[str]] = {}

        for command in visible_commands:
            # Prevent the command from showing as both a command and help topic in the output
            if command in help_topics:
                help_topics.remove(command)

            # Store the command within its category
            command_func = self.get_command_func(command)
            if command_func is not None:
                category = self.get_command_category(command_func)
                cmds_cats.setdefault(category, []).append(command)

        return cmds_cats, help_topics

    @classmethod
    def _build_help_parser(cls) -> Cmd2ArgumentParser:
        help_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(
            description="List available commands or provide detailed help for a specific command."
        )
        help_parser.add_argument(
            "-v",
            "--verbose",
            action="store_true",
            help="print a list of all commands with descriptions of each",
        )
        help_parser.add_argument(
            "command",
            nargs=argparse.OPTIONAL,
            help="command to retrieve help for",
            completer=cls.complete_help_command,
        )
        help_parser.add_argument(
            "subcommands",
            nargs=argparse.REMAINDER,
            help="subcommand(s) to retrieve help for",
            completer=cls.complete_help_subcommands,
        )
        return help_parser

    @with_argparser(_build_help_parser)
    def do_help(self, args: argparse.Namespace) -> None:
        """List available commands or provide detailed help for a specific command."""
        self.last_result = True

        if not args.command or args.verbose:
            cmds_cats, help_topics = self._build_command_info()

            if self.doc_leader:
                self.poutput()
                self.poutput(Text(self.doc_leader, style=Cmd2Style.HELP_LEADER))
            self.poutput()

            # Used to provide verbose table separation for better readability.
            previous_table_printed = False

            # Print commands grouped by category
            sorted_categories = sorted(cmds_cats.keys(), key=utils.DEFAULT_STR_SORT_KEY)
            all_cmds = {category: cmds_cats[category] for category in sorted_categories}

            for category, commands in all_cmds.items():
                if previous_table_printed:
                    self.poutput()

                self._print_documented_command_topics(category, commands, args.verbose)
                previous_table_printed = bool(commands) and args.verbose

            if previous_table_printed and help_topics:
                self.poutput()

            # Print help topics table
            self.print_topics(self.MISC_HEADER, help_topics, 15, 80)

        else:
            # Getting help for a specific command
            disabled = args.command in self.disabled_commands
            help_func = getattr(self, constants.HELP_FUNC_PREFIX + args.command, None)

            # If the command is disabled, then call the help function which was
            # overwritten by disable_command() to print the disabled message.
            if disabled:
                if help_func is not None:
                    help_func()
                else:
                    # Handle potential case where command is disabled by manually editing
                    # self.disabled_commands instead of using disable_command().
                    self._report_disabled_command_usage(message_to_print=f"{args.command} is currently disabled.")
                return

            command_func = self.get_command_func(args.command)
            parser = None if command_func is None else self.command_parsers.get(command_func)

            # If the command function uses argparse, then use argparse's help
            if command_func is not None and parser is not None:
                completer = parser.completer_class(parser, self)
                completer.print_help(args.subcommands, self.stdout)

            # If the command has a custom help function, then call it
            elif help_func is not None:
                help_func()

            # If the command function has a docstring, then print it
            elif command_func is not None and command_func.__doc__ is not None:
                self.poutput(pydoc.getdoc(command_func))

            # If there is no help information then print an error
            else:
                err_msg = self.help_error.format(args.command)
                self.perror(err_msg, style=None)
                self.last_result = False

    def _create_help_grid(self, title: str, *content: RenderableType) -> Table:
        """Create a titled grid for help headers with a ruler and optional content."""
        grid = Table.grid()
        grid.add_row(Text(title, style=Cmd2Style.HELP_HEADER))
        grid.add_row(Rule(style=Cmd2Style.TABLE_BORDER))
        for item in content:
            grid.add_row(item)
        return grid

    def print_topics(self, header: str, cmds: Sequence[str] | None, cmdlen: int, maxcol: int) -> None:  # noqa: ARG002
        """Print groups of commands and topics in columns and an optional header.

        Override of cmd's print_topics() to use Rich.

        :param header: string to print above commands being printed
        :param cmds: Sequence of topics to print
        :param cmdlen: unused, even by cmd's version
        :param maxcol: max number of display columns to fit into
        """
        if not cmds:
            return

        if header:
            self.poutput(
                self._create_help_grid(header),
                soft_wrap=False,
            )

        # Subtract 1 from maxcol to account for a one-space right margin.
        maxcol = min(maxcol, ru.console_width()) - 1
        self.columnize(cmds, maxcol)
        self.poutput()

    def _print_documented_command_topics(self, header: str, commands: Sequence[str], verbose: bool) -> None:
        """Print topics which are documented commands, switching between verbose or traditional output."""
        if not commands:
            return

        if not verbose:
            self.print_topics(header, commands, 15, 80)
            return

        topic_table = Cmd2SimpleTable(
            Column("Name", no_wrap=True),
            Column("Description", overflow="fold"),
        )

        # Try to get the documentation string for each command
        for command in commands:
            if (command_func := self.get_command_func(command)) is None:
                continue

            doc = command_func.__doc__

            # Attempt to locate the first documentation block
            cmd_desc = strip_doc_annotations(doc) if doc else ""

            # Add this command to the table
            topic_table.add_row(command, cmd_desc)

        self.poutput(
            self._create_help_grid(header, topic_table),
            soft_wrap=False,
        )
        self.poutput()

    def render_columns(self, str_list: Sequence[str] | None, display_width: int = 80) -> str:
        """Render a list of single-line strings as a compact set of columns.

        This method correctly handles strings containing ANSI style sequences and
        full-width characters (like those used in CJK languages). Each column is
        only as wide as necessary and columns are separated by two spaces.

        :param str_list: Sequence of single-line strings to display
        :param display_width: max number of display columns to fit into
        :return: a string containing the columnized output
        """
        if not str_list:
            return ""

        size = len(str_list)
        if size == 1:
            return str_list[0]

        rows: list[str] = []

        # Try every row count from 1 upwards
        for nrows in range(1, len(str_list)):
            ncols = (size + nrows - 1) // nrows
            colwidths = []
            totwidth = -2
            for col in range(ncols):
                colwidth = 0
                for row in range(nrows):
                    i = row + nrows * col
                    if i >= size:
                        break
                    x = str_list[i]
                    colwidth = max(colwidth, su.str_width(x))
                colwidths.append(colwidth)
                totwidth += colwidth + 2
                if totwidth > display_width:
                    break
            if totwidth <= display_width:
                break
        else:
            # The output is wider than display_width. Print 1 column with each string on its own row.
            nrows = len(str_list)
            ncols = 1
            max_width = max(su.str_width(s) for s in str_list)
            colwidths = [max_width]
        for row in range(nrows):
            texts = []
            for col in range(ncols):
                i = row + nrows * col
                x = "" if i >= size else str_list[i]
                texts.append(x)
            while texts and not texts[-1]:
                del texts[-1]
            for col in range(len(texts)):
                texts[col] = su.align_left(texts[col], width=colwidths[col])
            rows.append("  ".join(texts))

        return "\n".join(rows)

    def columnize(self, str_list: Sequence[str] | None, display_width: int = 80) -> None:
        """Display a list of single-line strings as a compact set of columns.

        Override of cmd's columnize() that uses the render_columns() method.
        The method correctly handles strings with ANSI style sequences and
        full-width characters (like those used in CJK languages).

        :param str_list: Sequence of single-line strings to display
        :param display_width: max number of display columns to fit into
        """
        columnized_strs = self.render_columns(str_list, display_width)
        self.poutput(columnized_strs)

    @staticmethod
    def _build_shortcuts_parser() -> Cmd2ArgumentParser:
        return argparse_utils.DEFAULT_ARGUMENT_PARSER(description="List available shortcuts.")

    @with_argparser(_build_shortcuts_parser)
    def do_shortcuts(self, _: argparse.Namespace) -> None:
        """List available shortcuts."""
        # Sort the shortcut tuples by name
        sorted_shortcuts = sorted(self.statement_parser.shortcuts, key=lambda x: utils.DEFAULT_STR_SORT_KEY(x[0]))
        result = "\n".join(f"{sc[0]}: {sc[1]}" for sc in sorted_shortcuts)
        self.poutput(f"Shortcuts for other commands:\n{result}")
        self.last_result = True

    @staticmethod
    def _build__eof_parser() -> Cmd2ArgumentParser:
        _eof_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description="Called when Ctrl-D is pressed.")
        _eof_parser.epilog = TextGroup(  # ty: ignore[invalid-assignment]
            "Note",
            "This command is for internal use and is not intended to be called from the command line.",
        )

        return _eof_parser

    @with_argparser(_build__eof_parser)
    def do__eof(self, _: argparse.Namespace) -> bool | None:
        """Quit with no arguments, called when Ctrl-D is pressed.

        This can be overridden if quit should be called differently.
        """
        self.poutput()

        # self.last_result will be set by do_quit()
        return self.do_quit("")

    @staticmethod
    def _build_quit_parser() -> Cmd2ArgumentParser:
        return argparse_utils.DEFAULT_ARGUMENT_PARSER(description="Exit this application.")

    @with_argparser(_build_quit_parser)
    def do_quit(self, _: argparse.Namespace) -> bool | None:
        """Exit this application."""
        # Return True to stop the command loop
        self.last_result = True
        return True

    @command_toolbar.quiesce_toolbar
    def select(self, opts: str | Iterable[str] | Iterable[tuple[Any, str | None]], prompt: str = "Your choice? ") -> Any:
        """Present a menu to the user.

        Modeled after the bash shell's SELECT.  Returns the item chosen.

        Argument ``opts`` can be:

          | a single string -> will be split into one-word options
          | a list of strings -> will be offered as options
          | a list of tuples -> interpreted as (value, text), so
                                that the return value can differ from
                                the text advertised to the user
        """
        local_opts: Iterable[str] | Iterable[tuple[Any, str | None]]
        if isinstance(opts, str):
            local_opts = cast(list[tuple[Any, str | None]], list(zip(opts.split(), opts.split(), strict=False)))
        else:
            local_opts = opts
        fulloptions: list[tuple[Any, str]] = []
        for opt in local_opts:
            if isinstance(opt, str):
                fulloptions.append((opt, opt))
            else:
                try:
                    val = opt[0]
                    text = str(opt[1]) if len(opt) > 1 and opt[1] is not None else str(val)
                    fulloptions.append((val, text))
                except (IndexError, TypeError):
                    fulloptions.append((opt[0], str(opt[0])))

        if self._is_tty_session(self.main_session):
            # Identify each entry to choice() by its position. A bare None from choice() then means cancellation
            # even when None is a menu value, and the menu compares positions instead of the caller's values.
            indexed_options = [(idx, text) for idx, (_, text) in enumerate(fulloptions)]
            try:
                while True:
                    with create_app_session(input=self.main_session.input, output=self.main_session.output) as app_session:
                        self._select_app_session = app_session
                        try:
                            reserved = self._reserved_toolbar
                            if (
                                reserved is not None
                                and reserved.can_manage(self.main_session)
                                and self._begin_prompt_above_reserved_rows(reserved)
                            ):
                                # ChoiceInput.prompt() constructs and runs in one step. Binding
                                # its application first gives the initial frame reserved geometry.
                                selection = ChoiceInput(
                                    message=prompt,
                                    options=indexed_options,
                                    enable_suspend=self.main_session.enable_suspend,
                                )._create_application()
                                # The toolbar is painted after a frame, and nothing else draws one while no key is
                                # typed. ChoiceInput takes no refresh interval, but its application does.
                                selection.refresh_interval = self.main_session.refresh_interval
                                with reserved.prompt_application(selection):
                                    result = selection.run()
                            else:
                                result = choice(message=prompt, options=indexed_options)
                        finally:
                            self._select_app_session = None
                            self._flush_pending_window_title_quietly()
                    if result is not None:
                        return fulloptions[result][0]
            except KeyboardInterrupt:
                self.poutput("^C")
                raise

        # Non-interactive fallback
        for idx, (_, text) in enumerate(fulloptions):
            self.poutput("  %2d. %s" % (idx + 1, text))  # noqa: UP031

        while True:
            try:
                response = self.read_input(prompt)
            except EOFError:
                response = ""
                self.poutput()
            except KeyboardInterrupt:
                self.poutput("^C")
                raise

            if not response:
                continue

            try:
                choice_idx = int(response)
                if choice_idx < 1:
                    raise IndexError  # noqa: TRY301
                return fulloptions[choice_idx - 1][0]
            except (ValueError, IndexError):
                self.poutput(f"'{response}' isn't a valid choice. Pick a number between 1 and {len(fulloptions)}:")

    @classmethod
    def _build_base_set_parser(cls) -> Cmd2ArgumentParser:
        # When completing value, we recreate the set command parser with a value argument specific to
        # the settable being edited. To make this easier, define a base parser with all the common elements.
        set_description = Text.assemble(
            "Set a settable parameter or show current settings of parameters.",
            "\n\n",
            (
                "Call without arguments for a list of all settable parameters with their values. "
                "Call with just param to view that parameter's value."
            ),
        )
        base_set_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=set_description)
        base_set_parser.add_argument(
            "param",
            nargs=argparse.OPTIONAL,
            help="parameter to set or view",
            choices_provider=cls._get_settable_choices,
            table_columns=["Value", "Description"],
        )

        return base_set_parser

    def complete_set_value(
        self, text: str, line: str, begidx: int, endidx: int, arg_tokens: Mapping[str, Sequence[str]]
    ) -> Completions:
        """Completes the value argument of set."""
        param = arg_tokens["param"][0]
        try:
            settable = self.settables[param]
        except KeyError as ex:
            raise CompletionError(param + " is not a settable parameter") from ex

        # Create a parser with a value field based on this settable
        settable_parser = self._build_base_set_parser()

        # Settables with choices list the values of those choices instead of the arg name
        # in help text and this shows in completion hints. Set metavar to avoid this.
        arg_name = "value"
        settable_parser.add_argument(
            arg_name,
            metavar=arg_name,
            help=settable.description,
            choices=settable.choices,
            choices_provider=settable.choices_provider,
            completer=settable.completer,
        )

        completer = settable_parser.completer_class(settable_parser, self)

        # Use raw_tokens since quotes have been preserved
        _, raw_tokens = self.tokens_for_completion(line, begidx, endidx)
        return completer.complete(text, line, begidx, endidx, raw_tokens[1:])

    @classmethod
    def _build_set_parser(cls) -> Cmd2ArgumentParser:
        # Create the parser for the set command
        set_parser = cls._build_base_set_parser()
        set_parser.add_argument(
            "value",
            nargs=argparse.OPTIONAL,
            help="new value for settable",
            completer=cls.complete_set_value,
            suppress_tab_hint=True,
        )

        return set_parser

    # Preserve quotes so users can pass in quoted empty strings and flags (e.g. -h) as the value
    @with_argparser(_build_set_parser, preserve_quotes=True)
    def do_set(self, args: argparse.Namespace) -> None:
        """Set a settable parameter or show current settings of parameters."""
        self.last_result = False

        if not self.settables:
            self.pwarning("There are no settable parameters")
            return

        if args.param:
            try:
                settable = self.settables[args.param]
            except KeyError:
                self.perror(f"Parameter '{args.param}' not supported (type 'set' for list of parameters).")
                return

            if args.value:
                # Try to update the settable's value
                try:
                    settable.value = su.strip_quotes(args.value)
                except ValueError as ex:
                    self.perror(f"Error setting {args.param}: {ex}")
                else:
                    # Create the feedback message using Rich Text for color
                    feedback_msg = Text.assemble(
                        f"{args.param} ─> ",
                        (f"{settable.value!r}", Cmd2Style.SUCCESS),
                    )
                    self.pfeedback(feedback_msg)

                    self.last_result = True
                return

            # Show one settable
            to_show: list[str] = [args.param]
        else:
            # Show all settables
            to_show = list(self.settables.keys())

        settable_table = Cmd2SimpleTable(
            Column("Name", no_wrap=True),
            Column("Value", overflow="fold"),
            Column("Description", overflow="fold"),
        )

        # Build the table and populate self.last_result
        self.last_result = {}  # dict[settable_name, settable_value]

        for param in sorted(to_show, key=utils.DEFAULT_STR_SORT_KEY):
            settable = self.settables[param]
            settable_table.add_row(
                param,
                str(settable.value),
                Text.from_ansi(settable.description),
            )
            self.last_result[param] = settable.value

        self.poutput()
        self.poutput(settable_table, soft_wrap=False)
        self.poutput()

    @classmethod
    def _build_shell_parser(cls) -> Cmd2ArgumentParser:
        shell_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description="Execute a command as if at the OS prompt.")
        shell_parser.add_argument("command", help="the command to run", completer=cls._complete_shell_command)
        shell_parser.add_argument(
            "command_args", nargs=argparse.REMAINDER, help="arguments to pass to command", completer=cls._complete_shell_arg
        )

        return shell_parser

    @staticmethod
    def _for_shell(completions: Completions) -> Completions:
        """Mark completions as being for part of the command line which is passed to a shell.

        This is what gets them quoted when one of them has a character which is special to that shell.
        """
        return dataclasses.replace(completions, _quote_for_shell=True)

    def _complete_shell_command(self, text: str, line: str, begidx: int, endidx: int) -> Completions:
        """Complete the command which do_shell passes to a shell."""
        return self._for_shell(self.shell_cmd_complete(text, line, begidx, endidx))

    def _complete_shell_arg(self, text: str, line: str, begidx: int, endidx: int) -> Completions:
        """Complete an argument of the command which do_shell passes to a shell."""
        return self._for_shell(self.path_complete(text, line, begidx, endidx))

    # Preserve quotes since we are passing these strings to the shell
    @with_argparser(_build_shell_parser, preserve_quotes=True)
    def do_shell(self, args: argparse.Namespace) -> None:
        """Execute a command as if at the OS prompt."""
        # Create a list of arguments to shell
        tokens = [args.command, *args.command_args]

        # Expand ~ where needed
        utils.expand_user_in_tokens(tokens)
        self._run_shell_command(" ".join(tokens))

    @command_toolbar.suspend_toolbar
    def _run_shell_command(self, command: str) -> None:
        """Run a command line in the OS shell and wait for it to finish.

        The shell interprets all of ``command``. Quote any part of it which isn't meant to be shell syntax,
        such as a file name, with ``utils._quote_shell_arg()``.

        :param command: the command line to run
        """
        import signal
        import subprocess

        kwargs: dict[str, Any] = {}

        # Set OS-specific parameters
        if sys.platform.startswith("win"):
            # Windows returns STATUS_CONTROL_C_EXIT when application stopped by Ctrl-C
            ctrl_c_ret_code = 0xC000013A
        else:
            # On POSIX, Popen() returns -SIGINT when application stopped by Ctrl-C
            ctrl_c_ret_code = signal.SIGINT.value * -1

            # On POSIX with shell=True, Popen() defaults to /bin/sh as the shell.
            # sh reports an incorrect return code for some applications when Ctrl-C is pressed within that
            # application (e.g. less). Since sh received the SIGINT, it sets the return code to reflect being
            # closed by SIGINT even though less did not exit upon a Ctrl-C press. In the same situation, other
            # shells like bash and zsh report the actual return code of less. Therefore, we will try to run the
            # user's preferred shell which most likely will be something other than sh. This also allows the user
            # to run builtin commands of their preferred shell.
            shell = os.environ.get("SHELL")
            if shell:
                kwargs["executable"] = shell

        # A terminal pipeline's consumer needs the terminal to drain the pipe, but a shell command writes into that pipe itself
        # rather than through self.stdout, which lends the terminal per write. Run the command inside the pipeline's job
        # instead, for as long as it runs: the consumer keeps the terminal, and Ctrl-C and Ctrl-Z reach both processes, as they
        # would in a shell pipeline. Only a command whose output goes to that pipeline joins it. A worker thread's command
        # stays out of it too: job control relays stops to the main thread, and only the main thread may change signal
        # handlers.
        pipeline = self._cur_pipe_proc_reader
        writer = utils._pipeline_writer_of(self.stdout)
        job_group = None
        if (
            pipeline is not None
            and writer is not None
            and writer.feeds(pipeline)
            and threading.current_thread() is threading.main_thread()
        ):
            # Read the group once: the pipeline's watcher may reap the consumer at any moment, which leaves none to join.
            job_group = pipeline._terminal_group
        joined_writer = writer if job_group is not None else None

        # Prevent KeyboardInterrupts while in the shell process. The shell process still receives the SIGINT: it is in our
        # process group or in the foreground pipeline's.
        with self.sigint_protection, contextlib.ExitStack() as terminal_stack:
            if pipeline is not None and joined_writer is not None:
                kwargs["process_group"] = job_group
                terminal_stack.enter_context(pipeline._lend_terminal())
            while True:
                try:
                    # For any stream that is a StdSim, we will use a pipe so we can capture its output. A command joining the
                    # pipeline writes to its consumer's pipe directly, after what cmd2 wrote before it. It is spawned inside
                    # the lend, which blocks SIGTTOU, and with the job's Ctrl-Z behavior.
                    stdout: Any = self.stdout
                    if joined_writer is not None:
                        self.stdout.flush()
                        stdout = joined_writer.producer_fileno()
                    elif isinstance(stdout, utils.StdSim):
                        stdout = subprocess.PIPE
                    with (
                        utils._sigttou_mask(block=False) if joined_writer is not None else contextlib.nullcontext(),
                        utils._session_leader_job_stops(pipeline) if joined_writer is not None else contextlib.nullcontext(),
                    ):
                        proc = subprocess.Popen(  # noqa: S602
                            command,
                            stdout=stdout,
                            stderr=subprocess.PIPE if isinstance(sys.stderr, utils.StdSim) else sys.stderr,
                            shell=True,
                            **kwargs,
                        )
                    break
                except PermissionError:
                    # The pipeline exited before the command could join its group.
                    if joined_writer is None:
                        raise
                    joined_writer = None
                    del kwargs["process_group"]
                    # The retry runs in our own group, so take the terminal back from the dead pipeline first. Its watcher left
                    # it lent, and the command would otherwise stop with SIGTTIN on its first terminal read, with nothing to
                    # resume it.
                    terminal_stack.close()

            # A command that joined the pipeline's job is waited for in short polls. Only the main thread runs Python signal
            # handlers, and the job-control stop the pipeline's watcher relays may wake another thread. Once the consumer and
            # its watcher are gone, the same wait relays the command's own stops, such as Ctrl-Z.
            joined_pipeline = pipeline if joined_writer is not None else None
            proc_reader = utils.ProcReader(proc, self.stdout, sys.stderr, pipeline=joined_pipeline)
            proc_reader.wait()

            # Save the return code of the application for use in a pyscript
            self.last_result = proc.returncode

            # If the process was stopped by Ctrl-C, then inform the caller by raising a KeyboardInterrupt.
            # This is to support things like stop_on_keyboard_interrupt in runcmds_plus_hooks().
            if proc.returncode == ctrl_c_ret_code:
                self._raise_keyboard_interrupt()

    @staticmethod
    def _reset_py_display() -> None:
        """Reset the dynamic objects in the sys module that the py and ipy consoles fight over.

        When a Python console starts it adopts certain display settings if they've already been set.
        If an ipy console has previously been run, then py uses its settings and ends up looking
        like an ipy console in terms of prompt and exception text. This method forces the Python
        console to create its own display settings since they won't exist.

        IPython does not have this problem since it always overwrites the display settings when it
        is run. Therefore, this method only needs to be called before creating a Python console.
        """
        # Delete any prompts that have been set
        attributes = ["ps1", "ps2", "ps3"]
        for cur_attr in attributes:
            with contextlib.suppress(KeyError):
                del sys.__dict__[cur_attr]

        # Reset functions
        sys.displayhook = sys.__displayhook__
        sys.excepthook = sys.__excepthook__

    def _set_up_py_shell_env(self, interp: InteractiveConsole) -> _SavedCmd2Env:
        """Set up interactive Python shell environment.

        :return: Class containing saved up cmd2 environment.
        """
        cmd2_env = _SavedCmd2Env()

        # Set up sys module for the Python console
        self._reset_py_display()

        # Enable completion if readline is available
        if not sys.platform.startswith("win"):
            import readline
            import rlcompleter

            # Save the current completer
            cmd2_env.completer = readline.get_completer()

            # Set the completer to use the interpreter's locals
            readline.set_completer(rlcompleter.Completer(interp.locals).complete)

            # Use the correct binding based on whether LibEdit or Readline is being used
            if "libedit" in (readline.__doc__ or ""):
                readline.parse_and_bind("bind ^I rl_complete")
            else:
                readline.parse_and_bind("tab: complete")

        return cmd2_env

    def _restore_cmd2_env(self, cmd2_env: _SavedCmd2Env) -> None:
        """Restore cmd2 environment after exiting an interactive Python shell.

        :param cmd2_env: the environment settings to restore
        """
        # Restore the readline completer
        if not sys.platform.startswith("win"):
            import readline

            readline.set_completer(cmd2_env.completer)

    @command_toolbar.suspend_toolbar
    def _run_python(self, *, pyscript: str | None = None) -> bool | None:
        """Run an interactive Python shell or execute a pyscript file.

        Called by do_py() and do_run_pyscript().

        If pyscript is None, then this function runs an interactive Python shell.
        Otherwise, it runs the pyscript file.

        :param pyscript: optional path to a pyscript file to run. This is intended only to be used by do_run_pyscript()
                         after it sets up sys.argv for the script. (Defaults to None)
        :return: True if running of commands should stop
        """
        self.last_result = False

        # Replace print() in the embedded Python environment. Standard print() writes to
        # sys.stdout, which bypasses cmd2 redirection (e.g., run_pyscript script.py > out.txt).
        # Using self.print_to(self.stdout) ensures output is capturable and respects 'allow_style'
        # without requiring the user to have access to 'self'.
        def py_print(
            *objects: Any,
            sep: str = " ",
            end: str = "\n",
            file: IO[str] | None = None,
            flush: bool = False,  # noqa: ARG001
        ) -> None:
            """Print objects to a stream, defaulting to self.stdout.

            This is used as the print() function within interactive Python shells and pyscripts.
            It wraps cmd2's print_to() method to honor output redirection and style settings.

            :param objects: objects to print (including Rich objects)
            :param sep: string to write between printed text. Defaults to " ".
            :param end: string to write at end of printed text. Defaults to a newline.
            :param file: file stream being written to. Defaults to self.stdout.
            :param flush: ignored as Rich-based output is flushed automatically. Defaults to False.
            """
            if file is None:
                file = self.stdout

            self.print_to(file, *objects, sep=sep, end=end)

        # Replace quit/exit in the embedded Python environment. Standard sys.exit()
        # would kill the entire application process; raising EmbeddedConsoleExit
        # allows the interpreter to return gracefully to the cmd2 prompt.
        def py_quit() -> None:
            """Exit an interactive Python shell or pyscript."""
            raise EmbeddedConsoleExit

        from .py_bridge import PyBridge

        add_to_history = self.scripts_add_to_history if pyscript else True
        py_bridge = PyBridge(self, add_to_history=add_to_history)
        saved_sys_path = None

        if self.in_pyscript():
            self.perror("Recursively entering interactive Python shells is not allowed")
            return None

        try:
            self._in_py = True
            py_code_to_run = ""

            # Make a copy of self.py_locals for the locals dictionary in the Python environment we are creating.
            # This is to prevent pyscripts from editing it. (e.g. locals().clear()). It also ensures a pyscript's
            # environment won't be filled with data from a previously run pyscript. Only make a shallow copy since
            # it's OK for py_locals to contain objects which are editable in a pyscript.
            local_vars = self.py_locals.copy()
            local_vars[self.py_bridge_name] = py_bridge
            local_vars["print"] = py_print
            local_vars["quit"] = py_quit
            local_vars["exit"] = py_quit

            if self.self_in_py:
                local_vars["self"] = self

            # Handle case where we were called by do_run_pyscript()
            if pyscript is not None:
                # Read the script file the way Python does: honor a byte order mark or a
                # PEP 263 coding declaration, and otherwise decode it as UTF-8.
                # tokenize.open() does this too, but it rewinds the file after finding the
                # encoding, which a named pipe can't do. So read the file once and decode a copy.
                expanded_filename = os.path.expanduser(pyscript)

                try:
                    with open(expanded_filename, "rb") as f:
                        script = io.BytesIO(f.read())
                    encoding, _ = tokenize.detect_encoding(script.readline)
                    script.seek(0)
                    with io.TextIOWrapper(script, encoding) as text:
                        py_code_to_run = text.read()
                except (OSError, SyntaxError, LookupError, UnicodeError) as ex:
                    self.perror(f"Error reading script file '{expanded_filename}': {ex}")
                    return None

                local_vars["__name__"] = "__main__"
                local_vars["__file__"] = expanded_filename

                # Place the script's directory at sys.path[0] just as Python does when executing a script
                saved_sys_path = list(sys.path)
                sys.path.insert(0, os.path.dirname(os.path.abspath(expanded_filename)))

            else:
                # This is the default name chosen by InteractiveConsole when no locals are passed in
                local_vars["__name__"] = "__console__"

            # Create the Python interpreter
            self.last_result = True
            interp = InteractiveConsole(locals=local_vars)

            # Check if we are running Python code
            if py_code_to_run:
                try:  # noqa: SIM105
                    interp.runcode(py_code_to_run)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                except BaseException:  # noqa: BLE001, S110
                    # We don't care about any exception that happened in the Python code
                    pass

            # Otherwise we will open an interactive Python shell
            else:
                cprt = 'Type "help", "copyright", "credits" or "license" for more information.'
                instructions = (
                    "Use `Ctrl-D` (Unix) / `Ctrl-Z` (Windows), `quit()`, `exit()` to exit.\n"
                    f'Run CLI commands with: {self.py_bridge_name}("command ...")'
                )
                banner = f"Python {sys.version} on {sys.platform}\n{cprt}\n\n{instructions}\n"

                saved_cmd2_env = None

                try:
                    # Get sigint protection while we set up the Python shell environment
                    with self.sigint_protection:
                        saved_cmd2_env = self._set_up_py_shell_env(interp)

                    # Since quit() or exit() raise an EmbeddedConsoleExit, interact() exits before printing
                    # the exitmsg. Therefore, we will not provide it one and print it manually later.
                    interp.interact(banner=banner, exitmsg="")
                except BaseException:  # noqa: BLE001, S110
                    # We don't care about any exception that happened in the interactive console
                    pass
                finally:
                    # Get sigint protection while we restore cmd2 environment settings
                    with self.sigint_protection:
                        if saved_cmd2_env is not None:
                            self._restore_cmd2_env(saved_cmd2_env)
                    self.poutput("Now exiting Python shell...")

        finally:
            # Nothing is called here, not even to begin signal protection. That is where Python acts on a Ctrl-C, and one
            # which came first would keep these from being restored.
            if saved_sys_path is not None:
                sys.path = saved_sys_path
            self._in_py = False

        return py_bridge.stop

    @staticmethod
    def _build_py_parser() -> Cmd2ArgumentParser:
        return argparse_utils.DEFAULT_ARGUMENT_PARSER(description="Run an interactive Python shell.")

    @with_argparser(_build_py_parser)
    def do_py(self, _: argparse.Namespace) -> bool | None:
        """Run an interactive Python shell.

        :return: True if running of commands should stop.
        """
        # self.last_result will be set by _run_python()
        return self._run_python()

    @classmethod
    def _build_run_pyscript_parser(cls) -> Cmd2ArgumentParser:
        run_pyscript_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(
            description="Run Python script within this application's environment."
        )
        run_pyscript_parser.add_argument("script_path", help="path to the script file", completer=cls.path_complete)
        run_pyscript_parser.add_argument(
            "script_arguments", nargs=argparse.REMAINDER, help="arguments to pass to script", completer=cls.path_complete
        )

        return run_pyscript_parser

    @with_argparser(_build_run_pyscript_parser)
    def do_run_pyscript(self, args: argparse.Namespace) -> bool | None:
        """Run Python script within this application's environment.

        :return: True if running of commands should stop
        """
        self.last_result = False

        # Expand ~ before placing this path in sys.argv just as a shell would
        args.script_path = os.path.expanduser(args.script_path)

        # Add some protection against accidentally running a non-Python file. The happens when users
        # mix up run_script and run_pyscript.
        if not args.script_path.endswith(".py"):
            self.pwarning(f"'{args.script_path}' does not have a .py extension")
            selection = self.select("Yes No", "Continue to try to run it as a Python script? ")
            if selection != "Yes":
                return None

        # Save current command line arguments
        orig_args = sys.argv

        try:
            # Overwrite sys.argv to allow the script to take command line arguments
            sys.argv = [args.script_path, *args.script_arguments]

            # self.last_result will be set by _run_python()
            py_return = self._run_python(pyscript=args.script_path)
        finally:
            # Restore command line arguments to original state
            sys.argv = orig_args

        return py_return

    @staticmethod
    def _build_ipython_parser() -> Cmd2ArgumentParser:
        return argparse_utils.DEFAULT_ARGUMENT_PARSER(description="Run an interactive IPython shell.")

    @with_argparser(_build_ipython_parser)
    @command_toolbar.suspend_toolbar
    def do_ipy(self, _: argparse.Namespace) -> bool | None:  # pragma: no cover
        """Run an interactive IPython shell.

        :return: True if running of commands should stop
        """
        self.last_result = False

        # Detect whether IPython is installed
        try:
            import traitlets.config.loader as traitlets_loader
            from IPython import start_ipython
            from IPython.terminal.interactiveshell import TerminalInteractiveShell
            from IPython.terminal.ipapp import TerminalIPythonApp
        except ImportError:
            self.perror("IPython package is not installed")
            return None

        from .py_bridge import PyBridge

        if self.in_pyscript():
            self.perror("Recursively entering interactive Python shells is not allowed")
            return None

        self.last_result = True

        try:
            self._in_py = True
            py_bridge = PyBridge(self)

            # Make a copy of self.py_locals for the locals dictionary in the IPython environment we are creating.
            # This is to prevent ipy from editing it. (e.g. locals().clear()). Only make a shallow copy since
            # it's OK for py_locals to contain objects which are editable in ipy.
            local_vars = self.py_locals.copy()
            local_vars[self.py_bridge_name] = py_bridge
            if self.self_in_py:
                local_vars["self"] = self

            # Configure IPython
            config = traitlets_loader.Config()
            config.InteractiveShell.banner2 = (
                "Entering an IPython shell. Type exit, quit, or Ctrl-D to exit.\n"
                f'Run CLI commands with: {self.py_bridge_name}("command ...")\n'
            )

            # Start IPython
            start_ipython(config=config, argv=[], user_ns=local_vars)
            self.poutput("Now exiting IPython shell...")

            # The IPython application is a singleton and won't be recreated next time
            # this function runs. That's a problem since the contents of local_vars
            # may need to be changed. Therefore, we must destroy all instances of the
            # relevant classes.
            TerminalIPythonApp.clear_instance()
            TerminalInteractiveShell.clear_instance()

            return py_bridge.stop
        finally:
            self._in_py = False

    @classmethod
    def _build_history_parser(cls) -> Cmd2ArgumentParser:
        history_description = "View, run, edit, save, or clear previously entered commands."

        history_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(
            description=history_description, formatter_class=ru.RawTextCmd2HelpFormatter
        )
        history_action_group = history_parser.add_mutually_exclusive_group()
        history_action_group.add_argument("-r", "--run", action="store_true", help="run selected history items")
        history_action_group.add_argument("-e", "--edit", action="store_true", help="edit and then run selected history items")
        history_action_group.add_argument(
            "-o",
            "--output-file",
            metavar="FILE",
            help="output commands to a script file, implies -s",
            completer=cls.path_complete,
        )
        history_action_group.add_argument("-c", "--clear", action="store_true", help="clear all history")

        history_format_group = history_parser.add_argument_group(title="formatting")
        history_format_group.add_argument(
            "-s",
            "--script",
            action="store_true",
            help="output commands in script format, i.e. without command numbers",
        )
        history_format_group.add_argument(
            "-x",
            "--expanded",
            action="store_true",
            help="output fully parsed commands with shortcuts, aliases, and macros expanded",
        )
        history_format_group.add_argument(
            "-v",
            "--verbose",
            action="store_true",
            help="display history and include expanded commands if they differ from the typed command",
        )
        history_format_group.add_argument(
            "-a",
            "--all",
            action="store_true",
            help="include persisted commands; required to run or edit commands from previous sessions",
        )

        history_arg_help = (
            "empty               current session (--all includes persisted commands)\n"
            "a                   one item by number in the full history\n"
            "a..b, a:b, a:, ..b  inclusive ranges in the full history\n"
            ":, ..               current session (--all includes persisted commands)\n"
            "string              items containing string\n"
            "/regex/             items matching regular expression"
        )
        history_parser.add_argument("arg", nargs=argparse.OPTIONAL, help=history_arg_help)

        return history_parser

    @with_argparser(_build_history_parser)
    def do_history(self, args: argparse.Namespace) -> bool | None:
        """View, run, edit, save, or clear previously entered commands.

        :return: True if running of commands should stop
        """
        self.last_result = False

        # -v must be used alone with no other options
        if args.verbose:  # noqa: SIM102
            if args.clear or args.edit or args.output_file or args.run or args.expanded or args.script:
                self.poutput("-v cannot be used with any other options")
                return None

        # -s and -x can only be used if none of these options are present: [-c -r -e -o -t]
        if (args.script or args.expanded) and (args.clear or args.edit or args.output_file or args.run):
            self.poutput("-s and -x cannot be used with -c, -r, -e, or -o")
            return None

        if args.clear:
            self.last_result = True

            # Clear command and prompt-toolkit history
            self.history.clear()
            cast(Cmd2History, self.main_session.history).clear()

            if self.persistent_history_file:
                try:
                    os.remove(self.persistent_history_file)
                except FileNotFoundError:
                    pass
                except OSError as ex:
                    self.perror(f"Error removing history file '{self.persistent_history_file}': {ex}")
                    self.last_result = False
                    return None

            return None

        if args.run and not args.arg:
            self.perror("Cowardly refusing to run all previously entered commands.")
            self.perror("If this is what you want to do, specify '1:' as the range of history.")
            return None

        # If an argument was supplied, then retrieve partial contents of the history, otherwise retrieve it all
        try:
            history = self._get_history(args)
        except (HistoryIndexError, HistoryFormatError) as ex:
            self.perror(str(ex))
            return None

        # Selection is independent of the requested action. Empty displays are harmless.
        if not history and (args.run or args.edit or args.output_file):
            is_search = args.arg and not self.history.spanpattern.fullmatch(args.arg)
            self.perror(NO_MATCHING_HISTORY_ITEMS if is_search else NO_HISTORY_ITEMS)
            return None

        if (args.run or args.edit) and not args.all and any(self.history.is_persisted(item) for item in history.values()):
            self.perror("Use --all to run or edit commands from previous sessions.")
            return None

        if args.run:
            stop = self.runcmds_plus_hooks(list(history.values()))
            self.last_result = True
            return stop
        if args.edit:
            fd, fname = tempfile.mkstemp(suffix=".txt", text=True)
            fobj: TextIO
            with os.fdopen(fd, "w", encoding="utf-8") as fobj:
                for command in history.values():
                    if command.statement.multiline_command:
                        fobj.write(f"{command.expanded}\n")
                    else:
                        fobj.write(f"{command.raw}\n")
            try:
                self.run_editor(fname)

                # self.last_result will be set by do_run_script()
                return self.do_run_script(su.quote(fname))
            finally:
                os.remove(fname)
        elif args.output_file:
            full_path = os.path.abspath(os.path.expanduser(args.output_file))
            try:
                with open(full_path, "w", encoding="utf-8") as fobj:
                    for item in history.values():
                        if item.statement.multiline_command:
                            fobj.write(f"{item.expanded}\n")
                        else:
                            fobj.write(f"{item.raw}\n")
                plural = "" if len(history) == 1 else "s"
            except OSError as ex:
                self.perror(f"Error saving history file '{full_path}': {ex}")
            else:
                self.pfeedback(f"{len(history)} command{plural} saved to {full_path}")
                self.last_result = True
        else:
            # Display the history items retrieved
            for idx, hi in history.items():
                self.poutput(hi.pr(idx, script=args.script, expanded=args.expanded, verbose=args.verbose))
            self.last_result = history
        return None

    def _get_history(self, args: argparse.Namespace) -> dict[int, HistoryItem]:
        """If an argument was supplied, then retrieve partial contents of the history; otherwise retrieve entire history.

        This function returns a dictionary with history items keyed by their positive 1-based index in ascending order.
        Index and range errors propagate to the caller. Empty selections return an empty dictionary.
        """
        if args.arg:
            if len(args.arg) > 1 and args.arg.startswith(r"/") and args.arg.endswith(r"/"):
                return self.history.regex_search(args.arg, args.all)
            if re.fullmatch(r"-?[0-9]+", args.arg):
                try:
                    index = int(args.arg)
                except ValueError:
                    # Python may reject integer strings exceeding its conversion limit.
                    raise HistoryIndexError(NO_HISTORY_ITEMS) from None
                if index == 0:
                    # Preserve the dedicated index-zero error and command-one reminder.
                    self.history.get(index)
                return self.history.span(f"{index}:{index}")
            if self.history.spanpattern.fullmatch(args.arg):
                return self.history.span(args.arg, args.all)
            return self.history.str_search(args.arg, args.all)

        # Get a copy of the history so it doesn't get mutated while we are using it.
        return self.history.span(":", args.all)

    def _initialize_history(self, hist_file: str) -> None:
        """Initialize history using history related attributes.

        :param hist_file: optional path to persistent history file. If specified, then history from
                          previous sessions will be included. Additionally, all history will be written
                          to this file when the application exits.
        """
        self.history = History()

        # With no persistent history, nothing else in this method is relevant
        if not hist_file:
            self.persistent_history_file = hist_file
            return

        hist_file = os.path.abspath(os.path.expanduser(hist_file))

        # On Windows, trying to open a directory throws a permission
        # error, not a `IsADirectoryError`. So we'll check it ourselves.
        if os.path.isdir(hist_file):
            self.perror(f"Persistent history file '{hist_file}' is a directory")
            return

        # Create the directory for the history file if it doesn't already exist
        hist_file_dir = os.path.dirname(hist_file)
        try:
            os.makedirs(hist_file_dir, exist_ok=True)
        except OSError as ex:
            self.perror(f"Error creating persistent history file directory '{hist_file_dir}': {ex}")
            return

        # Read history file
        try:
            with open(hist_file, "rb") as fobj:
                compressed_bytes = fobj.read()
        except FileNotFoundError:
            compressed_bytes = b""
        except OSError as ex:
            self.perror(f"Cannot read persistent history file '{hist_file}': {ex}")
            return

        # Register a function to write history at save
        import atexit

        self.persistent_history_file = hist_file
        atexit.register(self._persist_history)

        # Empty or nonexistent history file. Nothing more to do.
        if not compressed_bytes:
            return

        # Decompress history data
        try:
            import lzma as decompress_lib

            decompress_exceptions: tuple[type[Exception], ...] = (decompress_lib.LZMAError, UnicodeDecodeError)
        except ModuleNotFoundError:  # pragma: no cover
            import bz2 as decompress_lib  # type: ignore[no-redef]

            decompress_exceptions: tuple[type[Exception], ...] = (OSError, ValueError)  # type: ignore[no-redef]

        try:
            history_json = decompress_lib.decompress(compressed_bytes).decode(encoding="utf-8")
        except decompress_exceptions as ex:
            self.perror(
                f"Error decompressing persistent history data '{hist_file}': {ex}\n"
                f"The history file will be recreated when this application exits."
            )
            return

        # Decode history json
        import json

        try:
            self.history = History.from_json(history_json)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as ex:
            self.perror(
                f"Error processing persistent history data '{hist_file}': {ex}\n"
                f"The history file will be recreated when this application exits."
            )
            return

        self.history.start_session()

    def _persist_history(self) -> None:
        """Write history out to the persistent history file as compressed JSON."""
        if not self.persistent_history_file:
            return

        try:
            import lzma as compress_lib
        except ModuleNotFoundError:  # pragma: no cover
            import bz2 as compress_lib  # type: ignore[no-redef]

        # Truncate a copy so live history numbering and the session boundary are unchanged.
        history = History(self.history)
        history.truncate(self._persistent_history_length)
        history_json = history.to_json()
        compressed_bytes = compress_lib.compress(history_json.encode(encoding="utf-8"))

        # History can contain secrets typed as command arguments, so only its owner may read the file. O_BINARY keeps
        # Windows from translating newlines in the compressed data.
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(self.persistent_history_file, flags, 0o600)
            with os.fdopen(fd, "wb") as fobj:
                # The mode given to os.open() only applies to a new file. Older versions of cmd2 created this file
                # readable by everyone.
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                fobj.write(compressed_bytes)
        except OSError as ex:
            self.perror(f"Cannot write persistent history file '{self.persistent_history_file}': {ex}")

    @classmethod
    def _build_edit_parser(cls) -> Cmd2ArgumentParser:
        edit_description = "Run a text editor and optionally open a file with it."
        edit_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=edit_description)
        edit_parser.epilog = TextGroup(  # ty: ignore[invalid-assignment]
            "Note",
            Text.assemble(
                "To set a new editor, run: ",
                ("set editor <program>", Cmd2Style.COMMAND_LINE),
            ),
        )

        edit_parser.add_argument(
            "file_path",
            nargs=argparse.OPTIONAL,
            help="optional path to a file to open in editor",
            completer=cls.path_complete,
        )
        return edit_parser

    @with_argparser(_build_edit_parser)
    def do_edit(self, args: argparse.Namespace) -> None:
        """Run a text editor and optionally open a file with it."""
        # self.last_result will be set by do_shell() which is called by run_editor()
        self.run_editor(args.file_path)

    def run_editor(self, file_path: str | None = None) -> None:
        """Run a text editor and optionally open a file with it.

        :param file_path: optional path of the file to edit. Defaults to None.
        :raises ValueError: if self.editor is not set, or on Windows if the editor or file path contains a double quote
        """
        if not self.editor:
            raise ValueError("Please use 'set editor' to specify your text editing program of choice.")

        # The editor is an OS program like any the shell command runs, so removing or disabling that command stops the
        # editor too. A removed command raises AttributeError here and a disabled one reports that it is disabled.
        shell_func = self.do_shell
        if "shell" in self.disabled_commands:
            shell_func("")
            return

        # The editor and file path are data, not shell syntax. Quote them for the shell itself, and don't pass them back
        # through the command line parser, which doesn't understand the shell's quoting rules.
        command = utils._quote_shell_arg(os.path.expanduser(self.editor))
        if file_path:
            command += " " + utils._quote_shell_arg(os.path.expanduser(file_path))

        self._run_shell_command(command)

    @property
    def _current_script_dir(self) -> str | None:
        """Accessor to get the current script directory from the _script_dir LIFO queue."""
        if self._script_dir:
            return self._script_dir[-1]
        return None

    @classmethod
    def _build_base_run_script_parser(cls) -> Cmd2ArgumentParser:
        run_script_description = Text.assemble(
            "Run text script.",
            "\n\n",
            "Scripts should contain one command per line, entered as you would in the console.",
        )

        run_script_parser = argparse_utils.DEFAULT_ARGUMENT_PARSER(description=run_script_description)
        run_script_parser.add_argument(
            "script_path",
            help="path to the script file",
            completer=cls.path_complete,
        )

        return run_script_parser

    @classmethod
    def _build_run_script_parser(cls) -> Cmd2ArgumentParser:
        return cls._build_base_run_script_parser()

    @with_argparser(_build_run_script_parser)
    def do_run_script(self, args: argparse.Namespace) -> bool | None:
        """Run text script.

        :return: True if running of commands should stop
        """
        self.last_result = False
        expanded_path = os.path.abspath(os.path.expanduser(args.script_path))

        # A directory is not a script. This is checked by itself because a directory can report a size of zero, as
        # Windows does for some, and it would then be taken for an empty file below.
        if os.path.isdir(expanded_path):
            self.perror(f"Problem accessing script from '{expanded_path}': it is a directory")
            return None

        # Add some protection against accidentally running a Python file. The happens when users
        # mix up run_script and run_pyscript.
        if expanded_path.endswith(".py"):
            self.pwarning(f"'{expanded_path}' appears to be a Python file")
            selection = self.select("Yes No", "Continue to try to run it as a text script? ")
            if selection != "Yes":
                return None

        try:
            # An empty file is not an error, so just return
            if os.path.getsize(expanded_path) == 0:
                self.last_result = True
                return None

            # Make sure the file is ASCII or UTF-8 encoded text
            if not utils.is_text_file(expanded_path):
                self.perror(f"'{expanded_path}' is not an ASCII or UTF-8 encoded text file")
                return None

            # Read all lines of the script. utf-8-sig skips a byte order mark if the file starts with one.
            with open(expanded_path, encoding="utf-8-sig") as target:
                script_commands = target.read().splitlines()
        except OSError as ex:
            self.perror(f"Problem accessing script from '{expanded_path}': {ex}")
            return None

        orig_script_dir_count = len(self._script_dir)

        try:
            self._script_dir.append(os.path.dirname(expanded_path))
            stop = self.runcmds_plus_hooks(
                script_commands,
                add_to_history=self.scripts_add_to_history,
                stop_on_keyboard_interrupt=True,
            )
            self.last_result = True
            return stop
        finally:
            # Remove the script dir, if it was added before an exception occurred. Nothing is called here, since that is
            # where Python acts on a Ctrl-C, which would keep it.
            del self._script_dir[orig_script_dir_count:]

    @classmethod
    def _build__relative_run_script_parser(cls) -> Cmd2ArgumentParser:
        _relative_run_script_parser = cls._build_base_run_script_parser()

        # Append to existing description
        _relative_run_script_parser.description = Group(  # ty: ignore[invalid-assignment]
            cast(Group, _relative_run_script_parser.description),
            "\n",
            (
                "If this is called from within an already-running script, the filename will be "
                "interpreted relative to the already-running script's directory."
            ),
        )

        _relative_run_script_parser.epilog = TextGroup(  # ty: ignore[invalid-assignment]
            "Note",
            "This command is intended to be used from within a text script.",
        )

        return _relative_run_script_parser

    @with_argparser(_build__relative_run_script_parser)
    def do__relative_run_script(self, args: argparse.Namespace) -> bool | None:
        """Run text script.

        This command is intended to be used from within a text script.

        :return: True if running of commands should stop
        """
        script_path = args.script_path
        # NOTE: Relative path is an absolute path, it is just relative to the current script directory
        relative_path = os.path.join(self._current_script_dir or "", script_path)

        # self.last_result will be set by do_run_script()
        return self.do_run_script(su.quote(relative_path))

    def add_alert(
        self,
        *,
        msg: Any | None = None,
        soft_wrap: bool = True,
        prompt: str | None = None,
    ) -> None:
        """Queue an asynchronous alert to be displayed when the prompt is active.

        Examples:
            add_alert(msg="System error!")        # Print message only
            add_alert(prompt="user@host> ")       # Update prompt only
            add_alert(msg="Done", prompt="> ")    # Update both

        :param msg: an optional printable object (including Rich renderables) to be
                    printed above the prompt.
        :param soft_wrap: Enable soft wrap mode. This only applies with msg is not None.
                          Defaults to True. See print_to() docstring for more details on
                          this parameter.
        :param prompt: an optional string to dynamically replace the current prompt.

        """
        if msg is None and prompt is None:
            return

        with self._alert_condition:
            alert = AsyncAlert(msg=msg, soft_wrap=soft_wrap, prompt=prompt)
            self._alert_queue.append(alert)
            self._alert_condition.notify_all()

    def set_window_title(self, title: str) -> None:
        """Set the title of this application's terminal.

        The title is written to the output used by the main prompt, custom input prompts, and
        select() menus. That is a dummy output when stdin or stdout isn't a terminal, or when the
        terminal couldn't be set up. In that case, the title is written to the stdout this app was
        created with instead, if that is a terminal. Otherwise, no title is written.

        This can be called from any thread. If no prompt is running, then the title is written and
        flushed before this returns, and output errors propagate to the caller. Such a direct write
        from another thread isn't synchronized with other writers to the terminal, such as a prompt
        which is just starting or finishing.

        While a cmd2 prompt is running, the title is written on the prompt's event loop so it doesn't
        interleave with rendering. This also applies to a prompt-toolkit app that shares the title output
        and runs in the AppSession active when this Cmd was created. The title appears once the loop
        runs its next callback, which can be delayed while the loop is busy, such as in a slow completer.
        If several titles are set before then, only the latest is written. Output errors are ignored so
        they can't disrupt the prompt.

        The bottom toolbar's display counts as a prompt here. While it is shown during a command, the
        title is written on its event loop in the same way.

        :param title: the new window title
        """
        with self._window_title_lock:
            self._pending_window_title = title
            loop = self._get_prompt_loop()
            if loop is not None:
                if self._window_title_callback_loop is loop:
                    # A callback queued on this loop hasn't run yet, and it will write this title.
                    return

                try:
                    loop.call_soon_threadsafe(self._flush_pending_window_title_quietly)
                except RuntimeError:
                    # The loop closed after we found it, so the prompt is no longer rendering.
                    pass
                else:
                    # If the prompt finishes before the loop runs the callback, then the prompt's
                    # cleanup writes the pending title.
                    self._window_title_callback_loop = loop
                    return

            # Keep ownership until the direct write finishes, so another caller or prompt cleanup cannot consume
            # this request and receive or suppress its output error.
            self._flush_pending_window_title()

    def _get_prompt_loop(self) -> asyncio.AbstractEventLoop | None:
        """Return the event loop of the prompt-toolkit application drawing on this terminal, if one is running.

        An application's loop is set for its whole run, including startup and teardown, when its is_running flag
        is already cleared but the loop can still write to the terminal.
        """
        apps: list[Application[Any]] = [self.active_session.app]

        # The main thread clears these when select() finishes, so read each one only once.
        select_app_session = self._select_app_session
        if select_app_session is not None:
            select_app = select_app_session.app
            if select_app is not None:
                apps.append(select_app)

        # While a command runs, the bottom toolbar's display draws on this terminal from its own thread.
        toolbar = self._command_toolbar
        if toolbar is not None:
            apps.append(toolbar.app)

        for app in apps:
            loop = app.loop
            if loop is not None:
                return loop

        ambient_app = self._window_title_app_session.app
        if (
            ambient_app is not None
            and (loop := ambient_app.loop) is not None
            and ambient_app.output is self._get_window_title_output()
        ):
            # If the external app closes its loop before the callback runs, the title stays pending
            # until cmd2 cleans up a prompt or another title replaces it. See #1792.
            return loop
        return None

    def _get_window_title_fallback_output(self) -> Output | None:
        """Return an output for the stdout this app was created with, or None if that isn't a terminal.

        Window titles use it when the main session has a DummyOutput. It's created the first time a title needs it.
        This isn't a cached_property because inspect.getmembers() evaluates properties while this app is constructed.
        """
        if not self._window_title_fallback_checked:
            self._window_title_fallback_checked = True

            # A stream without isatty(), or a closed one, raises AttributeError or ValueError here.
            with contextlib.suppress(*_TERMINAL_INIT_ERRORS):
                if self._window_title_stdout.isatty():
                    self._window_title_fallback_output = create_output(stdout=self._window_title_stdout)

        return self._window_title_fallback_output

    def _get_window_title_output(self) -> Output:
        """Return the output which window titles are written to."""
        output = self.main_session.output
        if isinstance(output, DummyOutput) and (fallback := self._get_window_title_fallback_output()) is not None:
            return fallback
        return output

    def _flush_pending_window_title(self) -> None:
        """Write and flush the most recent title passed to set_window_title(), if it hasn't been written yet."""
        with self._window_title_lock:
            if self._writing_window_title:
                # This thread is already writing a title, such as when a signal handler calls set_window_title().
                # Writing now would nest inside that write, so leave the title pending for the outer call.
                return

            self._writing_window_title = True
            try:
                # Keep going until no newer title arrived during the last write, so the latest title always wins.
                while (title := self._pending_window_title) is not None:
                    self._pending_window_title = None
                    output = self._get_window_title_output()
                    # A reserved toolbar's paints and command output share this terminal from other threads, and
                    # every cmd2 writer serializes on its lock.
                    reserved = self._reserved_toolbar
                    with reserved.lock.transaction("window title") if reserved is not None else contextlib.nullcontext():
                        output.set_title(title)
                        output.flush()
            finally:
                self._writing_window_title = False

    def _flush_pending_window_title_quietly(self) -> None:
        """Flush a pending window title on a prompt's event loop or during its cleanup, ignoring output errors.

        An error here would otherwise disrupt the prompt or replace its result. Writing to a closed stream raises
        ValueError rather than OSError.
        """
        with self._window_title_lock:
            # Either this is the queued callback, or the prompt finished and its loop won't run that callback.
            # Either way, the next title set during a prompt needs a new callback.
            self._window_title_callback_loop = None
            with contextlib.suppress(OSError, ValueError):
                self._flush_pending_window_title()

    def enable_command(self, command: str) -> None:
        """Enable a command by restoring its functions.

        :param command: the command being enabled
        """
        # If the command is already enabled, then return
        if command not in self.disabled_commands:
            return

        command_func_name = constants.COMMAND_FUNC_PREFIX + command
        help_func_name = constants.HELP_FUNC_PREFIX + command
        completer_func_name = constants.COMPLETER_FUNC_PREFIX + command

        # Restore the command function to its original value
        dc = self.disabled_commands[command]
        setattr(self, command_func_name, dc.command_func)

        # Restore the help function to its original value
        if dc.help_func is None:
            delattr(self, help_func_name)
        else:
            setattr(self, help_func_name, dc.help_func)

        # Restore the completer function to its original value
        if dc.completer_func is None:
            delattr(self, completer_func_name)
        else:
            setattr(self, completer_func_name, dc.completer_func)

        # Remove the disabled command entry
        del self.disabled_commands[command]

    def enable_category(self, category: str) -> None:
        """Enable an entire category of commands.

        :param category: the category to enable
        """
        # If the category is already enabled, then return
        if category not in self.disabled_categories:
            return

        for command in list(self.disabled_commands):
            command_func = self.disabled_commands[command].command_func
            if self.get_command_category(command_func) == category:
                self.enable_command(command)

        del self.disabled_categories[category]

    def disable_command(self, command: str, message_to_print: str) -> None:
        """Disable a command and replace its functions with disabled versions.

        :param command: the command being disabled
        :param message_to_print: what to print when this command is run or help is called on it while disabled

                                 The variable cmd2.COMMAND_NAME can be used as a placeholder for the name of the
                                 command being disabled.
                                 ex: message_to_print = f"{cmd2.COMMAND_NAME} is currently disabled"
        """
        # If the command is already disabled, then return
        if command in self.disabled_commands:
            return

        # Make sure this is an actual command
        command_func = self.get_command_func(command)
        if command_func is None:
            raise AttributeError(f"'{command}' does not refer to a command")

        command_func_name = constants.COMMAND_FUNC_PREFIX + command

        help_func_name = constants.HELP_FUNC_PREFIX + command
        help_func = getattr(self, help_func_name, None)

        completer_func_name = constants.COMPLETER_FUNC_PREFIX + command
        completer_func = getattr(self, completer_func_name, None)

        # Add the disabled command record
        self.disabled_commands[command] = DisabledCommand(
            command_func=command_func,
            help_func=help_func,
            completer_func=completer_func,
        )

        # Replace command and help functions to report the disabled message
        message_to_print = message_to_print.replace(constants.COMMAND_NAME, command)
        new_cmd_func = functools.partial(
            self._report_disabled_command_usage,
            message_to_print=message_to_print,
        )

        # Ensure the replacement function identifies as the original for introspection
        functools.update_wrapper(new_cmd_func, command_func)
        setattr(self, command_func_name, new_cmd_func)

        new_help_func = functools.partial(
            self._report_disabled_command_usage,
            message_to_print=message_to_print,
        )
        if help_func is not None:
            functools.update_wrapper(new_help_func, help_func)
        setattr(self, help_func_name, new_help_func)

        # Replace completer with a function that returns nothing
        new_completer_func = functools.partial(self._disabled_completer)
        if completer_func is not None:
            functools.update_wrapper(new_completer_func, completer_func)
        setattr(self, completer_func_name, new_completer_func)

    def disable_category(self, category: str, message_to_print: str) -> None:
        """Disable an entire category of commands.

        :param category: the category to disable
        :param message_to_print: what to print when anything in this category is run or help is called on it
                                 while disabled. The variable cmd2.COMMAND_NAME can be used as a placeholder for the name
                                 of the command being disabled.
                                 ex: message_to_print = f"{cmd2.COMMAND_NAME} is currently disabled"
        """
        # If the category is already disabled, then return
        if category in self.disabled_categories:
            return

        all_commands = self.get_all_commands()

        for command in all_commands:
            command_func = self.get_command_func(command)
            if command_func is not None and self.get_command_category(command_func) == category:
                self.disable_command(command, message_to_print)

        self.disabled_categories[category] = message_to_print

    def _report_disabled_command_usage(self, *_args: Any, message_to_print: str, **_kwargs: Any) -> None:
        """Report when a disabled command or its help function is run.

        :param _args: not used
        :param message_to_print: the message reporting that the command is disabled
        :param _kwargs: not used
        """
        self.perror(message_to_print, style=None)

    def _disabled_completer(self, *_args: Any, **_kwargs: Any) -> Completions:
        """Completer function for a disabled command.

        :param _args: not used
        :param _kwargs: not used
        :return: an empty Completions object
        """
        return Completions()

    def cmdloop(self, intro: RenderableType = "") -> int:
        """Deal with extra features provided by cmd2, this is an outer wrapper around _cmdloop().

        _cmdloop() provides the main loop.  This provides the following extra features provided by cmd2:
        - intro banner
        - exit code

        :param intro: if provided this overrides self.intro and serves as the intro banner printed once at start
        :return: exit code
        """
        # cmdloop() expects to be run in the main thread to support extensive use of KeyboardInterrupts throughout the
        # other built-in functions. You are free to override cmdloop, but much of cmd2's features will be limited.
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("cmdloop must be run in the main thread")

        # Register signal handlers
        import signal

        original_sigint_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, self.sigint_handler)

        if not sys.platform.startswith("win"):
            original_sighup_handler = signal.getsignal(signal.SIGHUP)
            signal.signal(signal.SIGHUP, self.termination_signal_handler)

            original_sigterm_handler = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, self.termination_signal_handler)

        mcp = self._mcp
        try:
            with mcp.command_loop() if mcp is not None else contextlib.nullcontext():
                # Always run the preloop first
                for func in self._preloop_hooks:
                    func()
                self.preloop()

                # If an intro was supplied in the method call, allow it to override the default
                if intro:
                    self.intro = intro

                # Print the intro, if there is one, right after the preloop
                if self.intro:
                    self.poutput(self.intro)

                if mcp is not None:
                    mcp.preloop_finished()

                # And then call _cmdloop() to enter the main loop. The reservation is established
                # here, after the intro and any MCP warnings have been printed: it must not be
                # installed around output that belongs to the terminal's ordinary scrollback.
                with self._reserved_toolbar_context():
                    self._cmdloop()

                # Run the postloop() once the loop has ended
                for func in self._postloop_hooks:
                    func()
                self.postloop()
        finally:
            # Restore the original signal handlers however cmdloop() ends, and not before the postloop has run.
            # Leaving cmd2's handlers installed would outlive the application in its host process. Restoring
            # them before the postloop would leave it without the handler which exits on SIGHUP and SIGTERM.
            signal.signal(signal.SIGINT, original_sigint_handler)

            if not sys.platform.startswith("win"):
                signal.signal(signal.SIGHUP, original_sighup_handler)
                signal.signal(signal.SIGTERM, original_sigterm_handler)

        return self.exit_code

    ###
    #
    # plugin related functions
    #
    ###
    def _initialize_plugin_system(self) -> None:
        """Initialize the plugin system."""
        self._preloop_hooks: list[Callable[[], None]] = []
        self._postloop_hooks: list[Callable[[], None]] = []
        self._postparsing_hooks: list[Callable[[plugin.PostparsingData], plugin.PostparsingData]] = []
        self._precmd_hooks: list[Callable[[plugin.PrecommandData], plugin.PrecommandData]] = []
        self._postcmd_hooks: list[Callable[[plugin.PostcommandData], plugin.PostcommandData]] = []
        self._cmdfinalization_hooks: list[Callable[[plugin.CommandFinalizationData], plugin.CommandFinalizationData]] = []

    @classmethod
    def _validate_callable_param_count(cls, func: Callable[..., Any], count: int) -> None:
        """Ensure a function has the given number of parameters."""
        signature = inspect.signature(func)
        # validate that the callable has the right number of parameters
        nparam = len(signature.parameters)
        if nparam != count:
            plural = "" if nparam == 1 else "s"
            raise TypeError(f"{getattr(func, '__name__', 'hook')} has {nparam} positional argument{plural}, expected {count}")

    @classmethod
    def _validate_prepostloop_callable(cls, func: Callable[[], None]) -> None:
        """Check parameter and return types for preloop and postloop hooks."""
        cls._validate_callable_param_count(func, 0)
        # make sure there is no return annotation or the return is specified as None
        _, ret_ann = get_types(func)
        if ret_ann is not None:
            raise TypeError(f"{getattr(func, '__name__', 'hook')} must have a return type of 'None', got: {ret_ann}")

    def register_preloop_hook(self, func: Callable[[], None]) -> None:
        """Register a function to be called at the beginning of the command loop."""
        self._validate_prepostloop_callable(func)
        self._preloop_hooks.append(func)

    def register_postloop_hook(self, func: Callable[[], None]) -> None:
        """Register a function to be called at the end of the command loop."""
        self._validate_prepostloop_callable(func)
        self._postloop_hooks.append(func)

    @classmethod
    def _validate_postparsing_callable(cls, func: Callable[[plugin.PostparsingData], plugin.PostparsingData]) -> None:
        """Check parameter and return types for postparsing hooks."""
        cls._validate_callable_param_count(func, 1)
        type_hints, ret_ann = get_types(func)
        func_name = getattr(func, "__name__", "hook")
        if not type_hints:
            raise TypeError(f"{func_name} parameter is missing a type hint, expected: 'cmd2.plugin.PostparsingData'")
        par_ann = next(iter(type_hints.values()))
        if par_ann != plugin.PostparsingData:
            raise TypeError(f"{func_name} must have one parameter declared with type 'cmd2.plugin.PostparsingData'")
        if ret_ann != plugin.PostparsingData:
            raise TypeError(f"{func_name} must declare a return type of 'cmd2.plugin.PostparsingData'")

    def register_postparsing_hook(self, func: Callable[[plugin.PostparsingData], plugin.PostparsingData]) -> None:
        """Register a function to be called after parsing user input but before running the command."""
        self._validate_postparsing_callable(func)
        self._postparsing_hooks.append(func)

    CommandDataType = TypeVar("CommandDataType")

    @classmethod
    def _validate_prepostcmd_hook(
        cls, func: Callable[[CommandDataType], CommandDataType], data_type: type[CommandDataType]
    ) -> None:
        """Check parameter and return types for pre and post command hooks."""
        # validate that the callable has the right number of parameters
        cls._validate_callable_param_count(func, 1)

        type_hints, ret_ann = get_types(func)
        func_name = getattr(func, "__name__", "hook")
        if not type_hints:
            raise TypeError(f"{func_name} parameter is missing a type hint, expected: {data_type}")
        _param_name, par_ann = next(iter(type_hints.items()))
        # validate the parameter has the right annotation
        if par_ann != data_type:
            raise TypeError(f"argument 1 of {func_name} has incompatible type {par_ann}, expected {data_type}")
        # validate the return value has the right annotation
        if ret_ann is None:
            raise TypeError(f"{func_name} does not have a declared return type, expected {data_type}")
        if ret_ann != data_type:
            raise TypeError(f"{func_name} has incompatible return type {ret_ann}, expected {data_type}")

    def register_precmd_hook(self, func: Callable[[plugin.PrecommandData], plugin.PrecommandData]) -> None:
        """Register a hook to be called before the command function."""
        self._validate_prepostcmd_hook(func, plugin.PrecommandData)
        self._precmd_hooks.append(func)

    def register_postcmd_hook(self, func: Callable[[plugin.PostcommandData], plugin.PostcommandData]) -> None:
        """Register a hook to be called after the command function."""
        self._validate_prepostcmd_hook(func, plugin.PostcommandData)
        self._postcmd_hooks.append(func)

    @classmethod
    def _validate_cmdfinalization_callable(
        cls, func: Callable[[plugin.CommandFinalizationData], plugin.CommandFinalizationData]
    ) -> None:
        """Check parameter and return types for command finalization hooks."""
        cls._validate_callable_param_count(func, 1)
        type_hints, ret_ann = get_types(func)
        func_name = getattr(func, "__name__", "hook")
        if not type_hints:
            raise TypeError(f"{func_name} parameter is missing a type hint, expected: {plugin.CommandFinalizationData}")
        _, par_ann = next(iter(type_hints.items()))
        if par_ann != plugin.CommandFinalizationData:
            raise TypeError(
                f"{func_name} must have one parameter declared with type {plugin.CommandFinalizationData}, got: {par_ann}"
            )
        if ret_ann != plugin.CommandFinalizationData:
            raise TypeError(f"{func_name} must declare a return type of {plugin.CommandFinalizationData}")

    def register_cmdfinalization_hook(
        self, func: Callable[[plugin.CommandFinalizationData], plugin.CommandFinalizationData]
    ) -> None:
        """Register a hook to be called after a command is completed, whether it completes successfully or not."""
        self._validate_cmdfinalization_callable(func)
        self._cmdfinalization_hooks.append(func)

    def _resolve_func_self(
        self,
        cmd_support_func: Callable[..., Any],
        cmd_self: CmdOrSet | None,
    ) -> object | None:
        """Attempt to resolve a candidate instance to pass as 'self'.

        Used for an unbound class method that was used when defining command's argparse object.

        Since we restrict registration to only a single CommandSet
        instance of each type, using type is a reasonably safe way to resolve the correct object instance.

        :param cmd_support_func: command support function. This could be a completer or namespace provider
        :param cmd_self: The `self` associated with the command or subcommand
        """
        # figure out what class the command support function was defined in
        func_class: type[Any] | None = get_defining_class(cmd_support_func)

        # Was there a defining class identified? If so, is it a sub-class of CommandSet?
        if func_class is not None and issubclass(func_class, CommandSet):
            # Since the support function is provided as an unbound function, we need to locate the instance
            # of the CommandSet to pass in as `self` to emulate a bound method call.
            # We're searching for candidates that match the support function's defining class type in this order:
            #   1. Is the command's CommandSet a sub-class of the support function's class?
            #   2. Do any of the registered CommandSets in the Cmd2 application exactly match the type?
            #   3. Is there a registered CommandSet that is is the only matching subclass?

            func_self: CmdOrSet | None

            # check if the command's CommandSet is a sub-class of the support function's defining class
            if isinstance(cmd_self, func_class):
                # Case 1: Command's CommandSet is a sub-class of the support function's CommandSet
                func_self = cmd_self
            else:
                # Search all registered CommandSets
                func_self = None
                candidate_sets: list[CommandSet[Any]] = []
                for installed_cmd_set in self._installed_command_sets:
                    if type(installed_cmd_set) == func_class:  # noqa: E721
                        # Case 2: CommandSet is an exact type match for the function's CommandSet
                        func_self = installed_cmd_set
                        break

                    # Add candidate for Case 3:
                    if isinstance(installed_cmd_set, func_class):
                        candidate_sets.append(installed_cmd_set)
                if func_self is None and len(candidate_sets) == 1:
                    # Case 3: There exists exactly 1 CommandSet that is a sub-class match of the function's CommandSet
                    func_self = candidate_sets[0]
            return func_self
        return self
