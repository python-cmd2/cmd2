## 4.6.0 (TBD)

- Enhancements
    - Added an optional [MCP server](docs/features/mcp_server.md) to `Cmd`. Install `cmd2[mcp]` and
      set `mcp_port` to let local clients read the running application's help: its commands,
      arguments, shortcuts, aliases, and macros. The server offers one tool, `help`, which answers
      in plain text. It is read-only and disabled by default. The
      [Fleet console example](docs/examples/mcp_server.md) shows how to connect a client.
    - **Reserved rows for the bottom toolbar.** With `bottom_toolbar_mode=cmd2.ToolbarMode.AUTO`,
      the toolbar now has a terminal row of its own, which is withheld from scrolling, on terminals
      where that is known to work. Command output scrolls above it, so the toolbar is no longer
      erased and drawn again for each write, which could make it flicker. Elsewhere it is rendered
      as in 4.5.0, which `LEGACY` always does. `RESERVED` raises a `ValueError` where rows cannot be
      reserved. Reserved rendering is experimental, and the default is still `OFF`. Rows are
      reserved only with prompt-toolkit 3.0.53, and only where prompt-toolkit writes with its VT100
      output, as on Linux and macOS, or its Windows 10 output, as in Windows Terminal. The Windows
      console host is not supported, though `AUTO` selects reserved rendering there: use `LEGACY`.
      See
      [Where Reserved Rendering Is Used](docs/features/prompt.md#where-reserved-rendering-is-used)
      and the [Bottom Toolbar](docs/features/prompt.md#bottom-toolbar) documentation for details.
    - Added a `bottom_toolbar_reserved_lines` parameter to `Cmd`, for reserved rendering of a
      toolbar with up to three lines. The default is `1`, and `0` disables the toolbar. See
      [Number of Toolbar Lines](docs/features/prompt.md#number-of-toolbar-lines).
    - With reserved rendering, `Cmd.select()` keeps the toolbar visible while it waits, as
      `Cmd.read_input()` and `Cmd.read_secret()` do.
    - With reserved rendering, Ctrl-Z gives the reserved rows back to the shell before the process
      stops and takes them again when it resumes, and the built-in pager keeps the toolbar visible
      while it prepares a large first page.

- Bug Fixes
    - Commands which are made by the same function, such as a factory which returns a `do_*`
      function decorated with `@with_argparser` or `@with_annotated`, no longer all use the parser
      of whichever of them was used first.
    - With the bottom toolbar enabled, the last line of output from a shell command, a pipeline, or
      another program which was given the terminal is no longer erased if it does not end with a
      newline, as in `!printf foo`. What follows, such as the next prompt, starts on a new line.
    - The built-in pager (used by `Cmd.ppaged()`) now appears at once in reserved toolbar mode. Its
      first page had waited for the next toolbar refresh, and without a `refresh_interval` did not
      appear until a key was pressed.
    - A line of command output left unfinished before `Cmd.ppaged()` opens the built-in pager is no
      longer deleted in reserved toolbar mode.
    - The built-in pager now uses the terminal's alternate screen in reserved toolbar mode, as it
      does in legacy mode. It was drawn over the main screen, and left a page of paged rows, its key
      summary and a second toolbar row in the scrollback.
    - In reserved toolbar mode, a page of the built-in pager which fails on its way to the terminal
      is no longer followed by one drawn over the main screen, where it covered the command's
      earlier output. When it cannot be known whether the switch to the alternate screen was made,
      the terminal is sent back to the main screen and the next page switches again.
    - Command output wider than the terminal wraps in reserved toolbar mode on Windows, as it does
      in legacy mode. Everything past the last column of such a line was lost.
    - In reserved toolbar mode, output written while a frame of the built-in pager or a prompt is
      being prepared no longer leaves that frame, which is never shown, as the one the next frame is
      compared with. The next frame could draw nothing and leave the screen as it was.
    - In reserved toolbar mode, output written after such a frame is prepared and before it is shown
      no longer leaves the cursor recorded where that frame would have put it. The next frame could
      be drawn in the wrong rows.
    - The reserved bottom toolbar is drawn as a reverse-video bar, as the toolbar is in legacy mode.
      It was drawn as plain text. Theme rules for `bottom-toolbar` and `bottom-toolbar.text` now
      apply to its text as well as to the rest of the row.
    - Resizing the terminal while a command is printing no longer leaves parts of the toolbar in the
      command's output in reserved toolbar mode, or has lines of output written over each other. The
      size of the terminal is now looked at before each write, and the old toolbar is cleared from
      wherever the terminal has moved it. Output which is still on its way to the terminal at the
      moment of the resize can be affected.
    - Background output printed above an active reserved prompt through `run_in_terminal()` or
      `patch_stdout()` is preserved when the prompt redraws.
    - Reserved rendering preserves unfinished command output when the main prompt returns by
      starting the prompt on a fresh line. Trailing control sequences do not count as unfinished
      output, and a line another program finished during a terminal handoff is not given an extra
      blank line.
    - Falling back from reserved rendering during a command restores the native toolbar layout and
      stdout proxy, so a recovered toolbar remains visible during the command, including when the
      fallback happens while the command has handed the terminal to another program or while the
      built-in pager is open. A fallback during paging no longer flashes the command output through
      the pager, and the pager's exit restores the display even if that exit fails.
    - Resuming the reserved command display after a terminal handoff preserves the cursor column of
      unfinished guest output, so later command output continues the same line.
    - A reserved toolbar started in a terminal below the minimum height now activates when the
      terminal grows, including during a quiet command.
    - Reserved bottom toolbars now indicate clipped content with a right-edge ellipsis (`…`). Long
      lines are truncated without wrapping, and lines beyond the reserved rows are indicated instead
      of silently hiding content, including when the first line is empty. Trailing whitespace and a
      trailing newline are not marked, since nothing visible is lost.
    - Reserved bottom toolbars display control characters in caret notation, as legacy rendering
      does, instead of sending them to the terminal.
    - Resizing the terminal while a reserved toolbar is active now reinstalls the reserved rows for
      the new size and repaints the toolbar at the new bottom row, instead of leaving the renderer
      wrapping to the old width. A stale toolbar is no longer left behind when the terminal grows.
    - Command output that does not end in a newline (for example a progress line updated with a
      carriage return) is no longer erased by a reserved toolbar's redraw, its shutdown, or a
      terminal resize. The line in progress is preserved and the next write continues it. When
      shrinking leaves that line in the rows the toolbar takes, the line and its cursor are moved up
      into the usable region before the toolbar is painted.
    - Reserved rendering is no longer left suppressed, and the main prompt invisible, when a
      terminal that shrank below the two-row minimum during a command grows back afterward.
    - The built-in pager (used by `Cmd.ppaged()`) again displays its content in reserved toolbar
      mode. It had rendered nothing while still accepting its keys, because the command display's
      renderer frames were being suppressed.
    - Command output that does not end in a newline is no longer erased when a command finishes in
      reserved toolbar mode. The command display's shutdown had cleared the line still in progress.
    - Resizing the terminal during a quiet command is now detected on its own, through
      prompt-toolkit's terminal-size poll, instead of only when another event forces a redraw.
    - Growing the terminal back after it had shrunk below the two-row minimum now reacquires the
      reserved rows. A 24-to-2-to-24 resize sequence had left reserved rendering inactive.

- Breaking Changes
    - Replaced `enable_bottom_toolbar` with `bottom_toolbar_mode` in `Cmd.__init__()`. The default,
      `cmd2.ToolbarMode.OFF`, disables the toolbar. Use `cmd2.ToolbarMode.AUTO` where you previously
      passed `enable_bottom_toolbar=True`.

## 4.5.0 (2026-12-22)

- Enhancements
    - **Persistent bottom toolbar.** With `enable_bottom_toolbar=True`, the toolbar now stays
      visible and keeps refreshing while a command runs, instead of disappearing until the next
      prompt. Command output appears above it. See the
      [Bottom Toolbar](docs/features/prompt.md#bottom-toolbar) documentation for details. If your
      application already enables the toolbar, check the first two points below when you upgrade.
        - A command which uses the terminal itself should now do so inside the new
          `Cmd.suspend_bottom_toolbar()` context manager, which hides the toolbar in the meantime.
          This applies to calls to `input()`, subprocesses which use the terminal, and other
          terminal UIs.
        - `get_bottom_toolbar()` is now also called from a background thread while a command runs.
          Keep it fast, and use a lock when it reads state which a command or another thread
          modifies. Do not run commands from it, such as through `PyBridge`.
        - cmd2 hides the toolbar by itself while an external pager, an editor, a shell command, a
          Python script or an embedded Python shell runs, and while a command's output is piped to
          another program.
        - `Cmd.read_input()` and `Cmd.read_secret()` now keep the toolbar visible while they wait
          for input, and refresh it at the application's `refresh_interval`. `Cmd.select()` still
          hides it.
        - The next prompt starts on a new line even if a command's output does not end with one.
    - **Built-in pager.** `Cmd.ppaged()` can now show long output in a pager built into cmd2,
      instead of handing the terminal to an external program. This is now the default on Windows,
      and on every platform if the application enables the bottom toolbar, which stays visible and
      refreshing below the paged output. See the
      [Built-in pager](docs/features/os.md#built-in-pager) documentation for its keys and known
      limits.
        - **If your application sets its own `self.pager` or `self.pager_chop`**, also set
          `self.use_builtin_pager = False`. Otherwise, your pager is no longer used on Windows or
          with the toolbar enabled.
        - On macOS and Linux without the toolbar, the external pager remains the default. Set
          `self.use_builtin_pager = True` to use the built-in one there too.
        - It scrolls and searches with the keys of `less`, such as `Space`/`b`, `j`/`k`, `g`/`G`,
          `/`, `?`, `n`/`N`, and `q` to close. It searches for plain text, not regular expressions.
        - `chop=True` now works on every platform. It truncates long lines, marks them with `>` as
          `less` does, and lets you scroll them sideways. The default external pager on Windows,
          `more`, always wraps them.
        - Output which fits on the screen is printed directly. The pager takes over the whole screen
          for longer output, and leaves none of it in the terminal once it is closed, unlike
          `less -RXF`, the default external pager on macOS and Linux.
        - The external pager is still used while a prompt is waiting for input, inside
          `suspend_bottom_toolbar()`, in a terminal which cannot move the cursor (`TERM=dumb`), and
          when the built-in pager or the toolbar fails.
        - A theme can change two new styles: `Cmd2Style.PAGER_SEARCH_CURRENT`, for the current
          search match, and `Cmd2Style.PAGER_LINE_CONTINUES`, for the `>` on a truncated line.
    - **Better output in the classic Windows console** (`conhost.exe`). Output now uses the full
      width of the window, shows bold text, and keeps its styles in an external pager and while the
      bottom toolbar is displayed during a command. This console processes escape sequences only
      when asked to, so cmd2 mistook it for a legacy console. A real legacy console, which cannot
      process them, still shows no styles in either of those two cases.
    - Added `Cmd.get_command_category()`, which returns the help category a command is listed under.
      It replaces the private `_get_command_category()`.
    - Added `Cmd.get_argparse_command_spec()`, which returns what `@with_argparser` or
      `@with_annotated` recorded for a command: the source of its parser, and whether its arguments
      keep their quotes.
        - `ArgparseCommandSpec` is now frozen, so its fields cannot be reassigned.
        - Applications can share the parser in a spec's `parser_source`. To change a command's
          parser in one application, change the one which `self.command_parsers.get(func)` returns.
- Bug Fixes
    - Ctrl-C now works properly in several more cases:
        - While a command writes output faster than the terminal, or the program it is piped to, can
          take it. Previously, this usually reported `RuntimeError: reentrant call` instead of
          stopping the command, and a script went on to its next command.
        - While the program which a command is piped to is starting. Previously, a script went on to
          its next command.
        - Just as a command ends. Previously, all later output could keep going to the file,
          clipboard or program which that command's output was redirected to, or into the result of
          a `PyBridge` call. After `run_pyscript`, every later Python script could be refused as a
          recursive one.
        - While a command's output is redirected to a file. Previously, the next prompt began on the
          same line as the `^C`, and an extra line ending was written to the file.
        - After commands have run on several threads at once on free-threaded Python. Previously,
          Ctrl-C could be ignored for the rest of the session.
    - Non-ASCII text now works properly in several more cases:
        - Printing text which the output's encoding cannot represent, such as the name of a file
          which is not valid UTF-8, no longer makes everything printed after it fail with the same
          `UnicodeEncodeError`.
        - On Windows, `ppaged()` no longer sends non-ASCII text to `more`, which can silently drop
          lines of it. Where the built-in pager is not used, such text is printed without paging.
        - Appending a command's output to the clipboard with `>>` no longer fails if the clipboard
          holds text which the locale's encoding cannot represent, as is common on Windows before
          Python 3.15. After that failure, the application printed nothing more for the rest of the
          session.
        - On Windows, an emoji or another character outside the Basic Multilingual Plane can now be
          typed at a prompt, and in Windows Terminal it can also be pasted. Previously, a command
          which printed it failed with `surrogates not allowed` or printed `??`. Pasting one in the
          classic console (`conhost.exe`) still loses it.
    - The application now starts even if its persistent history file contains invalid UTF-8 or
      unexpected JSON values. As with other damaged history files, cmd2 prints an error, starts with
      an empty history, and replaces the file when the application exits.
    - `@with_annotated` commands now receive a new empty list each time an `append`, `extend`, or
      `append_const` option without a default is omitted. Previously, a command which modified that
      list changed what later calls received.
    - Quotes around part of an argument now protect redirection characters and command terminators.
      Previously, `mycommand --opt="age>30"` wrote its output to a file named `30"`, and
      `mycommand --opt="a|b"` tried to run `b"` as a shell command.
        - These quotes still remain part of the argument, and whitespace between them still ends it.
          Quote the whole value to avoid both, as in `mycommand --opt "a | b"`.
        - A pair of apostrophes in one argument counts as quotes too, so `say don't>can't` no longer
          redirects to a file.
    - Macros now expand correctly when an argument such as `{1}` is followed by an escaped one such
      as `{{1}}`, and when the value of an argument contains placeholder text. For example, after
      `macro create fake {1} "{{1}}"`, `fake help` now runs `help "{1}"`. Previously, it tried to
      run a command named `{1}`.
    - `history /` and `History.regex_search("/")` now return only the entries which contain a
      forward slash. Previously, they returned every entry.
    - Tab completion now works when a `choices_provider` or `completer` is a module-level lambda.
      `get_defining_class()` no longer raises `AttributeError` for such a lambda, for a function
      whose module cannot be found, or for an unbound method of a nested class.
    - A generator or another one-shot iterator is no longer used up the first time it is read:
        - As the `choices` of `read_input()`, it now provides tab completion. Previously, no choice
          was ever offered.
        - As the `choices` of a `Settable`, it now remains available for later assignments, error
          messages and tab completion.
        - As the tokens to match in `quote_specific_tokens()` or `unquote_specific_tokens()`, it now
          applies to every matching token.
    - `Cmd.select()` now returns `None` when the value of the entry selected in a terminal menu is
      `None`. Previously, the menu was displayed again.
    - The theme colors `white` and `bright_white` now work in what prompt-toolkit draws. Previously,
      `white` appeared bright white, and `bright_white` raised a `ValueError` when cmd2 applied the
      theme.
    - A command which runs while a prompt is reading input, such as one which `get_bottom_toolbar()`
      runs through `PyBridge`, no longer breaks that prompt. Previously, everything typed appeared
      twice, and keys such as `Tab` and the arrow keys did not work.
    - A `cmd2.Cmd` is now freed once nothing refers to it. Since 4.4.4, each one was kept in memory
      until the process ended. This mostly affected programs which create many of them, such as an
      application's test suite.
    - `cmdloop()` now restores the signal handlers it replaced even if it ends with an exception.
      Previously, cmd2's handlers stayed installed in a program which caught the exception and
      carried on.

## 4.4.5 (2026-12-02)

- Bug Fixes
    - A secret pasted into `read_secret()` with a newline after it is now submitted by that newline,
      and the newline is no longer returned as part of the secret. The whole paste is taken as one
      secret. Newlines before and after it are dropped and those inside it are kept, so a secret of
      several lines can still be pasted.
    - `read_input()` and `read_secret()` now remove trailing newlines from what they return when
      reading from a terminal, as their documentation says. Before, a pasted newline could be left
      on the end if the prompt had no key binding of cmd2's for a paste.
    - `run_script` now reports an error when it is given a directory which reports a size of zero,
      as Windows does for some directories. Before, it took such a directory for an empty script,
      printed nothing and set `last_result` to `True`.
    - When `ppaged()` detects a legacy Windows console, it now strips ANSI style codes before
      sending text to the external pager. This keeps the default Windows pager from displaying the
      codes as literal text.

## 4.4.4 (2026-11-30)

- Bug Fixes
    - Tab completion of a match which needs quotes, such as a file name with a space, now takes one
      press of Tab instead of two. The opening quote is inserted and the completion carries on in
      the same key press.
    - A match chosen from the completion menu now closes its quote and adds a trailing space.
      Previously the quote was left open, and running the command failed with
      `Invalid syntax: No closing quotation`. A directory still leaves its quote open so the rest of
      the path can be completed. See the
      [Quotes Added by Completion](docs/features/completion.md#quotes-added-by-completion)
      documentation for details.
        - `Completions.allow_finalization` used to be ignored when there were several matches. It
          now decides whether a match chosen from them closes its quote. If you have written a
          completer which offers matches the user keeps completing, like directories, alongside
          other matches, return `allow_finalization=False` for those results so the quote stays
          open.
    - On Windows, paths typed with forward slashes now complete properly. Shell command completion
      treats text such as `./my` and `C:/tools/my` as a path instead of searching `PATH` for a
      command of that name. Path completion keeps the separators as they were typed, so the first
      Tab extends the part which several matching names share.
    - `history --output-file` and `history --edit` now write their files as UTF-8, which is what
      `run_script` reads. On a locale whose encoding is not UTF-8, such as Korean or Japanese
      Windows, a history with non-ASCII text was written in the locale's encoding. `run_script` then
      rejected the saved file as not being ASCII or UTF-8 text, and `history --edit` did not run the
      edited commands.
    - `run_script` now skips a UTF-8 byte order mark at the start of a script file, which some
      Windows editors and Windows PowerShell 5.1 write. Previously the mark became part of the first
      command, so that command was not recognized.
    - `run_pyscript` now reads a script the way Python does, instead of in the locale's encoding. It
      honors a byte order mark or a PEP 263 coding declaration, and otherwise reads the script as
      UTF-8. On a locale whose encoding is not UTF-8, a UTF-8 script with non-ASCII text used to
      fail with `UnicodeDecodeError` or run with garbled strings. A script which cannot be decoded
      is now reported as an error reading the script file.
        - A script saved in another encoding, such as the locale's, now needs a coding declaration
          like `# -*- coding: cp949 -*-`, as it does when Python runs it.
    - A window title set from another thread with `set_window_title()` no longer interleaves with
      the drawing of a prompt-toolkit application which a command runs itself, such as
      `prompt_toolkit.prompt()` or the prompt of the `ipy` command. The title is now written on that
      application's event loop, as it already was for `cmd2`'s own prompts. This applies when the
      application shares this app's terminal output and runs in the `AppSession` which was current
      when the `Cmd` was created.
    - The `save_help_text.py` example script now writes its output file as UTF-8. On a locale whose
      encoding is not UTF-8, it could fail with `UnicodeEncodeError` on a character in the help text
      which that encoding lacks.

## 4.4.3 (2026-11-16)

- Bug Fixes
    - `ppaged()` now prints its output when the configured pager program cannot be run, for example
      where `less` is not installed. Previously only the shell's error was shown and the output was
      lost. A pager command which could not be run is not tried again while the application is
      running, so the shell's error is shown once for each pager command instead of every time.
    - A command which prints through a `cmd2` console of its own, such as a `Cmd2GeneralConsole`
      showing a Rich progress bar, no longer ends with a `BrokenPipeError` message when its output
      is piped to something that exits early, as `head` does. `cmd2` now ends the command quietly
      instead, printing `broken_pipe_warning` if it is set. `cmd2` consoles now raise
      `ConsoleBrokenPipeError`, a new subclass of `BrokenPipeError` whose `file` attribute is the
      stream which broke.
    - Fixed tab completion of file paths and shell commands, and `get_exes_in_path()`, for names
      containing square brackets. This includes a working directory, home directory, or `PATH`
      directory with brackets in its name.
    - File path completion, shell command completion, and `get_exes_in_path()` now match `*` and `?`
      literally instead of returning nothing when the text being completed contains one, so names
      containing those characters can be completed.
    - Tab completion now quotes a match which has a character that is special to a shell, such as
      `*`, `?`, `(`, `&`, or `$`, when the text being completed is passed to a shell: the arguments
      of the `shell` command and everything after a pipe. This keeps the shell from expanding or
      misreading the completed name. Everywhere else, only a match with a space is quoted, as
      before. See the
      [Special Characters in Paths](docs/features/completion.md#special-characters-in-paths)
      documentation for details.
    - `get_exes_in_path()`, `find_editor()`, and shell command completion no longer skip `PATH`
      entries which are symbolic links to directories.
    - `find_editor()` now finds the `edit` editor on Windows. It was the preferred default editor
      there but could never be found because it was searched for without its `.exe` extension, so
      the default editor on a Windows machine which has `edit` changes to it.
- Enhancements
    - Added the
      [rich_progress.py](https://github.com/python-cmd2/cmd2/blob/main/examples/rich_progress.py)
      example, which shows how to display the progress of long-running commands with Rich status
      spinners and progress bars. See the new
      [Updating Output in Place](docs/features/generating_output.md#updating-output-in-place)
      documentation for details, including why a carriage return embedded in a string passed to
      `poutput()` does not move the cursor.
    - Added the
      [textual_tty_toolbar.py](https://github.com/python-cmd2/cmd2/blob/main/examples/textual_tty_toolbar.py)
      example, which shows how to keep a bottom toolbar on the screen while commands run by running
      a `cmd2` application inside a Textual application which draws the toolbar. See
      [Embedding in Textual](docs/examples/embedding_in_textual.md#a-bottom-toolbar-which-stays-while-commands-run)
      for how it works and what it costs.

## 4.4.2 (2026-11-11)

- Security
    - Fixed shell command injection through file names in the `edit` command and `Cmd.run_editor()`.
      A file name containing shell syntax such as `$(...)` or backticks was interpreted by the shell
      instead of being passed to the editor as-is. On Windows, `run_editor()` now raises
      `ValueError` for an editor or file path containing a double quote, which cannot be passed
      safely to `cmd.exe`.
    - The persistent history file is now readable and writable only by its owner (mode `0600` on
      POSIX), since history can contain secrets typed as command arguments. The permissions of an
      existing history file are tightened the next time history is saved.

## 4.4.1 (2026-11-02)

- Enhancements
    - Improve PyPI release security by publishing
      [provenance](https://docs.pypi.org/using-pypi/package-security/provenance/) info via shared
      attestations.

## 4.4.0 (2026-10-31) 🎃

- Breaking Changes
    - `set_window_title()` is now an instance method. Call `app.set_window_title(title)` or
      `self.set_window_title(title)` so title changes use that application's terminal.
    - `History.get()` and `History.span()` now raise `HistoryIndexError`, an `IndexError` subclass,
      for invalid indices and bounded ranges selecting no history items. Unbounded ranges (`:` and
      `..`) can still return an empty dictionary. Starts before the beginning of history are
      rejected rather than clamped. Malformed ranges, including zero endpoints, raise
      `HistoryFormatError`, a `ValueError` subclass. The `history` command reports these selection
      errors without a traceback hint, and index zero includes the reminder that the first command
      is command 1.
    - End-only ranges now start at command 1 in the full history, including persisted commands, just
      like explicit-start ranges and single indices. Bare `history` and unbounded ranges still
      select only the current session unless `--all` is supplied.
    - Replaying or editing a selection containing persisted commands now requires `--all`. This
      includes single indices and bounded ranges. Displaying or saving these selections does not
      require `--all`, and command numbers are unchanged.
    - Running, editing, or saving an empty history selection now fails before replay, opening an
      editor, or creating or overwriting a file. This includes `history -o FILE` and `history -e`
      with no selector in an empty session, and actions on searches with no matches. Empty unbounded
      selections report `No history items in range`, while search misses report
      `No matching history items`; displaying them still succeeds without output. The no-argument
      `history --run` safety refusal is unchanged.
    - `History` now records which entries were loaded before the session started instead of keeping
      a plain start index. Entries added after `start_session()` belong to the current session
      wherever they are placed, including entries inserted at the front of the history.
      `session_start_index` is now computed as the index just past the last persisted entry.
      Assigning it marks only the entries already in the list, so assign it or call
      `start_session()` after loading entries. After the list is reordered,
      `history[history.session_start_index:]` can omit current-session entries; use
      `History.is_persisted()` to check an entry instead.
- Bug Fixes
    - Fixed history ranges starting past the end selecting the last command. Invalid indices and
      bounded ranges selecting no items report `No history items in range` before running, editing,
      or saving commands.
    - Negative single-index history selections now display and return the positive command number.
    - History regular expressions containing range separators are now handled as regex searches.
      Other selectors are treated as numbers or ranges only when they match the supported syntax;
      strings such as URLs, `a:b`, `+1`, and `1_0` remain literal searches.
    - Fixed `History.truncate()` leaving the current session's start index unchanged. Code calling
      it directly would then have retained current-session entries hidden from unbounded ranges and
      searches. Interactive `history` use was unaffected, since `cmd2` only truncates when
      persisting history at exit.
    - Fixed changing a `History` list in place moving commands between the persisted history and the
      current session. Deleting, inserting, assigning, reordering (such as `reverse()` and
      `sort()`), or repeating entries no longer shows persisted commands as current or hides
      current-session commands, and `history --run` and `history --edit` still require `--all` for a
      moved persisted command. Equal commands from different sessions remain separate entries.
    - Fixed `set_window_title()` leaving title changes buffered until the next prompt render. The
      title is now flushed before the method returns when no prompt is running. While a prompt or
      `select()` menu is running, it is written on that prompt's event loop so it doesn't interleave
      with rendering, and output errors are ignored so they can't disrupt the prompt. Titles are
      still written to a terminal stdout when prompts use a dummy output, such as when stdin isn't a
      terminal.
- Enhancements
    - Added `History.is_persisted()` to check whether a history entry was loaded from a previous
      session.

## 4.3.1 (2026-10-24)

- Bug Fixes
    - Fixed `@with_annotated` command `--help` output bypassing the application's output stream,
      leaving redirected help files empty and preventing help from being captured by embedded apps.
- Enhancements
    - Added the
      [textual_tty_embed.py](https://github.com/python-cmd2/cmd2/blob/main/examples/textual_tty_embed.py)
      example, which embeds a `cmd2` application in a [Textual](https://textual.textualize.io/)
      application using [textual-tty](https://github.com/ttygroup/textual-tty). The Textual
      application shows a realtime status panel beside the `cmd2` application, which can display
      much richer information than a bottom toolbar. See the
      [Embedding in Textual](docs/examples/embedding_in_textual.md) documentation for details.

## 4.3.0 (2026-10-13)

- Stabilized features
    - `@with_annotated` is no longer experimental. It was introduced as an experimental feature in
      4.0.0 and is now a fully supported way to define a command's arguments, alongside
      `@with_argparser`. This covers the decorator and its supporting API in `cmd2.annotated`,
      including `Argument`, `Option`, `Group`, and `ArgumentBlock`.
      [Annotated Argument Processing](https://cmd2.readthedocs.io/en/latest/features/annotated/).
- Bug Fixes
    - On POSIX, piping a command's output to an interactive program such as `less`
      (`help -v | less`) now runs that program as the terminal's foreground job, as a shell pipeline
      does. It had run in a separate session that never received the terminal, so Ctrl-Z and `fg`
      did not suspend and resume it together with cmd2. The program now owns the terminal as it
      starts, so a pager can set its terminal modes, and Ctrl-C and Ctrl-Z reach the whole pipeline.
      Pipes started from a worker thread, or whose output does not go to the terminal, such as one
      nested in a command whose own output is piped, still run in their own session
    - A `shell` command piped to an interactive program, such as `shell git log | less`, now joins
      the pipeline's job, so both processes receive Ctrl-C and Ctrl-Z
    - On Windows, fixed piped output appearing garbled in console programs such as `more`
      (`help -v | more`), a regression in 4.2.4. Pipes are written as UTF-8, but console programs
      decode their input with the console's code page. While a pipe or the pager runs, cmd2 now sets
      the console to UTF-8 (code page 65001, as `chcp 65001` does) and restores its code pages
      afterward, so console programs and UTF-8 tools such as `rg` both read the output correctly
    - When copying a command's output to the clipboard (`help >`) fails, later commands' output is
      no longer written to the temporary file that held it
    - When a pipe's process cannot be started, for instance because no more processes can be created
      or `$SHELL` names a program that cannot run, both ends of the pipe are now closed rather than
      left open
    - When a pipe's process exits before the command runs, what it wrote, such as the shell's
      "command not found", is no longer lost when cmd2 captures the output, as in a pyscript

## 4.2.4 (2026-09-08)

- Bug Fixes
    - Fixed output redirection and piping raising `UnicodeEncodeError` and leaving an empty file
      behind. Command output is rendered by Rich and contains box-drawing characters, which no
      `cp125x` Windows ANSI code page can represent, so redirecting or piping it failed. This
      affects current Windows 11 with default settings on Python 3.11 through 3.14, not only older
      systems. Redirection targets and pipes now use UTF-8 explicitly
    - Fixed the right prompt being redrawn beside every accepted command line in the scrollback.
      prompt-toolkit includes it in the final frame of each prompt, which is the frame left on the
      terminal; it is now hidden there, as the bottom toolbar already was, and stays on the live
      prompt line only

## 4.2.3 (2026-09-02)

- Bug Fixes
    - Fix some links which were broken when published to PyPI
- Enhancements
    - Converted `BoundCommandFunc` and `UnboundCommandFunc` TypeAliases in `types.py` to Protocol
      classes for stricter type checking on `cmd2` command method references

## 4.2.2 (2026-08-25)

- Documentation Improvements
    - Improved documentation in attempt at making some recommended best-practices more discoverable
    - Fixed the broken `cmd_as_argument` example

## 4.2.1 (2026-08-22)

- Enhancements
    - Added bracketed paste support so multiple pasted commands execute sequentially and multiline
      commands continue as expected.
- Bug Fixes
    - Enabled Ctrl-Z suspension at the prompt

## 4.2.0 (2026-08-06)

- Enhancements
    - `@with_annotated` argument groups can now contain an `ArgumentBlock`'s arguments. A `Group`
      member names a command-line argument, and a block expands into one argument per field, so its
      fields are named: `Group("host", "port")`.
- Breaking Changes
    - A `Group` member now names an argument rather than a parameter. The two differ only for an
      `ArgumentBlock` parameter, which is expanded away and has no argument of its own:
      `Group("conn")` now raises `ValueError` pointing at the block's fields. It previously produced
      an empty argument group in `groups=` and a `KeyError` in `mutually_exclusive_groups=`.
    - Whether a `Group` member exists is now validated when the parser is built rather than at
      decoration time, because a block's field names cannot be known without resolving its type
      hint, and resolving hints eagerly would break forward-referenced annotations. A typo in a
      member name still raises `ValueError`, but on first use of that command rather than at class
      definition. The spec-shape rules (a member listed twice, a member in two groups,
      `required=True` on a plain group, the mutex nesting rules) are unaffected and still hard-fail
      at decoration time.
- Bug Fixes
    - Fixed `@with_annotated(base_command=True)` not listing its subcommands under the positional
      arguments section of the parent command's `--help`, unlike `argparse` and
      `Cmd2ArgumentParser`. They were placed in an untitled section of their own instead. Passing
      `subcommand_title` or `subcommand_description` still gives the subcommands a dedicated section
      ([#1715](https://github.com/python-cmd2/cmd2/issues/1715)).
    - Fix `@with_annotated` decorator so using `ArgumentBlock` works with groups
      ([#1718](https://github.com/python-cmd2/cmd2/issues/1718)).
    - Fixed bug where already sorted `choices_provider` results were being re-sorted
      ([#1727](https://github.com/python-cmd2/cmd2/issues/1727)).

## 4.1.2 (2026-07-16)

- Enhancements
    - Added possibility to use rich Text objects to set the description argument of a `Settable`
    - Removed redundant `ipython` import which slowed application startup time

## 4.1.1 (2026-07-09)

- Bug Fixes
    - Fixed a couple type issues that emerged with the upgrade to `mypy` 2.2.0
- Enhancements
    - Async alert messages can now be Rich renderables.

## 4.1.0 (2026-07-07)

- Breaking Changes
    - Renamed the `bottom_toolbar` argument in `Cmd.__init__()` to `enable_bottom_toolbar`. It is
      also now strictly an `__init__` parameter and not an instance attribute.
    - `complete_in_thread` is now strictly an `__init__` parameter and not an instance attribute of
      `Cmd`.
    - `get_rprompt()` is now only called if the `enable_rprompt` argument in `Cmd.__init__()` is set
      to `True`.
- Bug Fixes
    - Fixed type hinting so that methods decorated with `with_annotated` no longer trigger spurious
      mypy errors and preserve their original signature.
    - Fixed cmd2 bypassing NO_COLOR and allow_style when setting prompt-toolkit's color depth.
- Enhancements
    - New `cmd2.Cmd` parameters
        - **complete_in_thread**: (boolean) if `True`, then completion will run in a separate
          thread. If `False` then completion runs in the main thread and causes it to block if slow.
          Defaults to `True`.
        - **refresh_interval**: (float) How often, in seconds, to automatically refresh the UI.
          Defaults to 0.0. This is used for bottom toolbars and right prompts which have dynamic
          content needing to be refreshed at regular intervals and not just when a key is pressed.
    - Improved
      [getting_started.py](https://github.com/python-cmd2/cmd2/blob/main/examples/getting_started.py)
      example
        - Shows how to properly and safely use a background thread to update the bottom toolbar with
          dynamic content
        - Demonstrates how to use the `@with_argparser` and `@with_argument_block` decorators for
          parsing command arguments
- Experimental features
    - `@with_annotated` now supports `frozenset[T]` collection parameters, alongside the existing
      `list[T]`, `set[T]`, and `tuple[T, ...]` collection types.
    - `@with_annotated` mutually exclusive groups now accept a `title`/`description` to render the
      group as a titled help section (argparse's one supported nesting, a mutex inside an argument
      group), declared in one place with no paired `groups=` entry.
    - `@with_annotated` now validates `groups` / `mutually_exclusive_groups` specs eagerly at
      decoration time, so a misconfigured group (a member that names no parameter, a parameter
      placed in two groups, a mutex group spanning or partially overlapping argument groups, a
      titled section declared in two places, or `Group(required=True)` on a plain group) hard-fails
      when the class is defined instead of being deferred to first command use where the error was
      swallowed. The checks read parameter names only, so forward-referenced annotations still
      decorate cleanly.
    - `Argument`/`Option` accept a new `allow_unknown_entry` flag for `Enum` parameters. When set, a
      command-line token matched by neither a member value nor name is routed through the enum's own
      [`_missing_`](https://docs.python.org/3/library/enum.html#enum.Enum._missing_) hook, so an
      enum can resolve aliases, alternate spellings, or special keywords. A token that `_missing_`
      declines (returns `None`) is still rejected.
    - `@with_annotated` now supports a union of `Enum` subclasses (e.g. `EnumA | EnumB`). Each
      member keeps its own converter and a token resolves to the first member that accepts it, so
      when two members share a representation the earlier one in the union wins. A member whose
      `_missing_` raises on a token declines it (the next member is still tried) rather than
      aborting the union, and a merged "choose from ..." error is raised only when every member
      declines. Unions containing a `Literal` or any non-`Enum` member are still rejected as
      ambiguous.
    - `Argument`/`Option` accept new `converter` and `preprocess` hooks for custom string
      conversion, giving `@with_annotated` parity with a hand-built `add_argument(type=...)` (a raw
      `type=` in the metadata is still rejected). `converter` is a `Callable[[str], Any]` that
      replaces the inferred `type=` converter; because it owns the conversion, the annotation may be
      any type (an otherwise unsupported type like `datetime`, or an otherwise-ambiguous
      multi-member union like `int | str`, becomes legal) and the inferred `choices`/completer are
      dropped. `preprocess` is a `Callable[[str], str]` that runs before the inferred converter,
      transforming the raw token while keeping the inferred `type=`/`choices`/completer (e.g.
      `preprocess=str.lower` on an `Enum`). The two are mutually exclusive on one parameter and
      neither may be combined with a value-less action.
    - `@with_annotated` now supports reusable argument blocks: a parameter typed with a `@dataclass`
      that subclasses the new `cmd2.ArgumentBlock` trait expands each field into a flat command-line
      argument, and the parsed values are reconstructed into a dataclass instance passed to the
      command, letting several commands reuse the same fields without duplication. See the
      [annotated](docs/features/annotated.md) documentation.
    - A command can share an argument block with its subcommands via `cmd2_base_args` /
      `cmd2_parent_args` parameters, passing parent-level options down without redeclaring them.

## 4.0.0 (2026-06-05)

### Summary

`cmd2` now has a dependency on
[prompt-toolkit](https://github.com/prompt-toolkit/python-prompt-toolkit) which serves as a
pure-Python cross-platform replacement for
[GNU Readline](https://tiswww.case.edu/php/chet/readline/rltop.html). Previously, `cmd2` had used
different `readline` dependencies on each Operating System (OS) which was at times a very
frustrating developer and user experience due to small inconsistencies in these different readline
libraries. Now we have consistent cross-platform support for tab-completion, user terminal input,
and history. Additionally, this opens up some cool advanced features such as support for syntax
highlighting of user input while typing, auto-suggestions similar to those provided by the fish
shell, and the option for a persistent bottom bar that can display realtime status updates while the
prompt is displayed.

### Details

- Breaking Changes
    - Removed all use of `readline` built-in module and underlying platform libraries
    - Deleted `cmd2.rl_utils` module which dealt with importing the proper `readline` module for
      each platform and provided utility functions related to `readline`
    - Added a dependency on `prompt-toolkit` and a new `cmd2.pt_utils` module with supporting
      utilities
    - Dropped support for Python 3.10. `cmd2` now requires Python 3.11 or later
    - Removed **Transcript Testing** feature set along with the `history -t` option for generating
      transcript files and the `cmd2.transcript` module
        - This was an extremely brittle regression testing framework which should never have been
          built into cmd2
        - We recommend using [pytest](https://docs.pytest.org/) for unit and integration tests and
          [Robot Framework](https://robotframework.org/) for acceptance tests. Both of these
          frameworks can be used to create tests which are far more reliable and less brittle.
    - Async specific: `prompt-toolkit` starts its own `asyncio` event loop in every `cmd2`
      application
        - Removed `cmd2.Cmd.terminal_lock` as it is no longer required to support things like
          `cmd2.Cmd.async_alert`
        - Removed `cmd2.Cmd.async_refresh_prompt` and `cmd2.Cmd.need_prompt_refresh` as they are no
          longer needed
    - `completer` functions must now return a `cmd2.Completions` object instead of `list[str]`.
    - `choices_provider` functions must now return a `cmd2.Choices` object instead of `list[str]`.
    - An argparse argument's `descriptive_headers` field is now called `table_columns`.
    - `CompletionItem.descriptive_data` is now called `CompletionItem.table_data`.
    - Removed `DEFAULT_DESCRIPTIVE_HEADERS`. This means you must define `table_columns` when using
      `CompletionItem.table_data` data.
    - `Cmd.default_sort_key` moved to `utils.DEFAULT_STR_SORT_KEY`.
    - Moved completion state data, which previously resided in `Cmd`, into other classes.
        - `Cmd.matches_sorted` -> `Completions.is_sorted` and `Choices.is_sorted`
        - `Cmd.completion_hint` -> `Completions.hint`
        - `Cmd.formatted_completions` -> `Completions.table` (Now a Rich Table)
        - `Cmd.allow_appended_space/allow_closing_quote` -> `Completions.allow_finalization`
    - Removed `Cmd.matches_delimited` since it's no longer used.
    - Removed `flag_based_complete` and `index_based_complete` functions since their functionality
      is already provided in arpgarse-based completion.
    - Changed `Statement.multiline_command` from a string to a bool.
    - Made `Statement.arg_list` a property which generates the list on-demand.
    - Renamed `Statement.output` to `Statement.redirector`.
    - Renamed `Statement.output_to` to `Statement.redirect_to`.
    - Removed `Statement.pipe_to` since it can be handled by `Statement.redirector` and
      `Statement.redirect_to`.
    - Changed `StatementParser.parse_command_only()` to return a `PartialStatement` object.
    - Renamed `Macro.arg_list` to `Macro.args`.
    - Removed `terminal_utils.py` since `prompt-toolkit` provides this functionality.
    - Replaced `async_alert()` and `async_update_prompt()` with a single function called
      `add_alert()`. This new function is thread-safe and does not require you to acquire a mutex
      before calling it like the previous functions did.
    - Removed `Cmd.default_to_shell`.
    - Removed `Cmd.ruler` since `cmd2` no longer uses it.
    - All parsers used with `cmd2` commands must be an instance of `Cmd2ArgumentParser` or a child
      class of it.
    - Renamed `set_default_argument_parser_type()` to `set_default_argument_parser()`.
    - Renamed `set_default_ap_completer_type()` to `set_default_argparse_completer()`.
    - Removed `set_ap_completer_type()` and `get_ap_completer_type()` since `completer_class` is now
      a public member of `Cmd2ArgumentParser`.
    - Moved `set_parser_prog()` to `Cmd2ArgumentParser.update_prog()`.
    - Renamed `cmd2_handler` to `cmd2_subcommand_func` in the `argparse.Namespace` for clarity.
    - Removed `Cmd2AttributeWrapper` class. `argparse.Namespace` objects passed to command functions
      now contain direct attributes for `cmd2_statement` and `cmd2_subcommand_func`.
    - Renamed `cmd2/command_definition.py` to `cmd2/command_set.py`.
    - Removed `Cmd.doc_header` and the `with_default_category` decorator. Help categorization is now
      driven by the `DEFAULT_CATEGORY` class variable (see **Simplified command categorization** in
      the Enhancements section below for details).
    - Removed `Cmd.undoc_header` since all commands are now considered categorized.
    - Renamed `Cmd.cmd_func()` to `Cmd.get_command_func()`.
    - `cmd2` no longer sets a default title for a subparsers group. If you desire a title, you will
      need to pass one in like this `parser.add_subparsers(title="subcommands")`. This is standard
      `argparse` behavior.
    - `TextGroup` now implements `HelpFormatterRenderable` (see Enhancements section below for more
      details).
        - Removed `formatter_creator` parameter from `TextGroup.__init__()`.
        - Removed `Cmd2ArgumentParser.create_text_group()` method.
    - `argparse` and `Rich` integration refactoring:
        - Renamed `argparse_custom` module to `argparse_utils`.
        - Moved the following classes from `argparse_utils` to `rich_utils`:
            - `Cmd2HelpFormatter`
            - `ArgumentDefaultsCmd2HelpFormatter`
            - `MetavarTypeCmd2HelpFormatter`
            - `RawDescriptionCmd2HelpFormatter`
            - `RawTextCmd2HelpFormatter`
            - `TextGroup`
        - Replaced the global `APP_THEME` constant in `rich_utils.py` with `get_theme()`,
          `reset_theme()`, and `update_theme()` functions in `theme.py` to support lazy
          initialization and safer in-place updates of the theme.
    - Renamed `Cmd._command_parsers` to `Cmd.command_parsers`.
    - Removed `RichPrintKwargs` `TypedDict` in favor of using `Mapping[str, Any]`, allowing for
      greater flexibility in passing keyword arguments to `console.print()` calls.
    - Removed `always_show_hint` settable as it provided a poor user experience with
      `prompt-toolkit`
    - `cmd2` redirection only captures output directed to `self.stdout` (e.g., via
      `self.poutput()`). Standard `print()` calls write directly to `sys.stdout` and are not
      captured. However, `print()` calls within `pyscripts` and the interactive Python shell are
      treated as command output and sent to `self.stdout`, allowing them to be captured.
    - Verbose help table descriptions are no longer generated from help function output. The system
      now relies exclusively on command function docstrings.
    - Removed `feedback_to_output` settable and changed `cmd2.Cmd.pfeedback` to always print to
      `self.stdout`
    - Removed `Cmd.parseline()` since it was unused and merely wrapped
      `StatementParser.parse_command_only()`.
- Enhancements
    - New `cmd2.Cmd` parameters
        - **auto_suggest**: (boolean) if `True`, provide fish shell style auto-suggestions. These
          are grayed-out hints based on history. User can press right-arrow key to accept the
          provided suggestion.
        - **bottom toolbar**: (boolean) if `True`, present a persistent bottom toolbar capable of
          displaying realtime status information while the prompt is displayed, see the
          `cmd2.Cmd2.get_bottom_toolbar` method that can be overridden as well as the updated
          `getting_started.py` example
    - New `cmd2.Cmd` methods
        - **get_bottom_toolbar**: populates bottom toolbar if `bottom_toolbar` is `True`
        - **get_rprompt**: override to populate right prompt
        - **pre_prompt**: hook method that is called before the prompt is displayed, but after
          `prompt-toolkit` event loop has started
        - **read_secret**: read secrets like passwords without displaying them to the terminal
        - **ppretty**: a cmd2-compatible replacement for `rich.pretty.pprint()`
    - New settables:
        - **max_column_completion_results**: (int) Maximum number of completion results to display
          in a single column
        - **traceback_show_locals**: (bool) Display local variables in tracebacks
    - `cmd2.Cmd.select` has been revamped to use the
      [choice](https://python-prompt-toolkit.readthedocs.io/en/3.0.52/pages/asking_for_a_choice.html)
      function from `prompt-toolkit` when both **stdin** and **stdout** are TTYs
    - Add support for Python 3.15 by fixing various bugs related to internal `argparse` changes
    - Added `common_prefix` method to `cmd2.string_utils` module as a replacement for
      `os.path.commonprefix` since that is now deprecated in Python 3.15
    - Simplified command categorization:
        - By default, all commands in a class are grouped under its `DEFAULT_CATEGORY`.
        - Individual commands can still be manually moved using the `with_category()` decorator.
        - For more details and examples, see the [Help](docs/features/help.md) documentation and the
          `examples/default_categories.py` file.
    - `CommandSet` is now a generic class, which allows developers to parameterize it with their
      specific `cmd2.Cmd` subclass (e.g.,`class MyCommandSet(CommandSet[MyApp]):`). This provides
      full type hints and IDE autocompletion for `self._cmd` without needing to override and cast
      the property.
    - Added `traceback_kwargs` attribute to allow customization of Rich-based tracebacks.
    - Added `HelpFormatterRenderable` protocol and `HelpContent` type alias to support context-aware
      help content in `argparse`.
    - The `print()` function available in a `pyscript` writes to `self.stdout` and respects the
      `allow_style` setting. It also supports printing `Rich` objects.
    - Added `Cmd2ArgumentParser.output_to()` context manager to temporarily set the output stream
      during `argparse` operations. This is helpful for directing output for functions like
      `parse_args()`, which default to `sys.stdout` and lack a `file` argument.
    - Added ability to customize `prompt-toolkit` completion menu colors by overriding the following
      fields in the `cmd2` theme:
        - `Cmd2Style.COMPLETION_MENU` - Base style for the entire completion menu container (sets
          the background)
        - `Cmd2Style.COMPLETION_MENU_COMPLETION` -Style for an individual, non-selected completion
          item
        - `Cmd2Style.COMPLETION_MENU_CURRENT` - Style for the currently selected completion item
        - `Cmd2Style.COMPLETION_MENU_META` - Style for "meta" information shown alongside a
          completion
        - `Cmd2Style.COMPLETION_MENU_META_CURRENT`- Style for meta info of current item
    - Updated `set` command to consolidate its confirmation output into a single, colorized line.
      The confirmation now uses `pfeedback()`, allowing it to be silenced when the `quiet` settable
      is enabled.
    - `alias` and `macro` subcommands for `create` and `delete` now output their non-essential
      success case output using `pfeedback`
- Experimental features
    - New `@with_annotated` decorator, a type-hint-driven alternative to `@with_argparse` that
      builds the parser automatically from a command's signature (positional/option inference,
      enum/literal/path/collection handling, subcommands, groups, mutex). See the
      [annotated_example.py](https://github.com/python-cmd2/cmd2/blob/main/examples/annotated_example.py)
      example for demonstration of usage.
        - This feature allows declaring `cmd2` command parameters using type hints using syntax
          essentially identical to that used by [Typer](https://typer.tiangolo.com/)
        - You use declarative syntax to define the arguments a command takes and the
          `@with_annotated` decorator builds an `argparse` parser for you

## 3.5.1 (2026-04-24)

- Bug Fixes
    - Fixed `ArgparseCompleter.print_help()` not passing file stream to recursive call.
    - Fixed issue where `constants.REDIRECTION_TOKENS` was being mutated.

## 3.5.0 (2026-04-13)

- Bug Fixes
    - Fixed issue where Rich stripped colors from text in test environments where TERM=dumb.

## 3.4.0 (2026-03-03)

- Enhancements
    - Moved cmd2-specific printing logic from `Cmd.print_to()` into `Cmd2BaseConsole.print()` and
      `Cmd2BaseConsole.log()`. This removes need to pass a console object to `Cmd.print_to()`.
    - Addressed a bug in `rich.console.Console` where complex renderables (like `Table` and `Rule`)
      may not receive formatting settings passed to `console.print()` and `console.log()`.

- Breaking Changes
    - Renamed the `destination` parameter of `Cmd.print_to()` back to `file` since you can no longer
      pass in a console.

## 3.3.0 (2026-03-01)

- Enhancements
    - Added ability to pass a console object to `Cmd.print_to()`. This provides support for things
      like wrapping a `print_to()` call in a `console.status()` or `console.capture()` context
      manager.

- Breaking Changes
    - Renamed the `file` parameter of `Cmd.print_to()` to `destination` to support file-like objects
      and console objects.
    - `Cmd2BaseConsole(file)` argument is now a keyword-only argument to be consistent with the
      `rich.console.Console` class.

## 3.2.2 (2026-02-21)

- Bug Fixes
    - Updated `rich_utils.ANSI_STYLE_SEQUENCE_RE` to only match ANSI SGR (Select Graphic Rendition)
      sequences for text styling. It previously also matched DEC Private Mode sequences.

## 3.2.1 (2026-02-21)

- Bug Fixes
    - The `async_alert` and `async_prompt_update` methods of `cmd2.Cmd` now respect the current
      value of the `allow_style` settable
        - If `allow_style` is `NEVER`, all style-related ANSI escape codes will be stripped to
          ensure plain text output

## 3.2.0 (2026-02-05)

- Bug Fixes
    - Fixed incompatibilities with Python 3.14.3.

- Potentially Breaking Changes
    - To avoid future incompatibilities with argparse, we removed most of our overridden help
      functions. This should not break an application, but it could affect unit tests which parse
      help text.

## 3.1.3 (2026-02-03)

- Bug Fixes
    - Fixed issue where `delimiter_complete()` could cause more matches than display matches
    - Fixed issue where `CommandSet` registration did not respect disabled categories

## 3.1.2 (2026-01-26)

- Bug Fixes
    - Fixed missing `typing-extensions` dependency for Python 3.10

## 3.1.1 (2026-01-26)

- Bug Fixes
    - Fixed bug where `rich-argparse` was not coloring cmd2's custom `nargs` formatting

## 3.1.0 (2025-12-25)

- Potentially Breaking Changes
    - `cmd2` no longer has a dependency on `cmd` and `cmd2.Cmd` no longer inherits from `cmd.Cmd`
        - We don't _think_ this should impact users, but there is theoretically a possibility
        - This opens the door for more impactful changes in the next major release

## 3.0.0 (2025-12-07)

### Summary

`cmd2` now has a dependency on [rich](https://github.com/Textualize/rich) for rich text and pretty
formatting in the terminal. Previously, `cmd2` had a large amount of custom code for this purpose
that predated the existence of `rich`. This opens the door to even more beautiful `cmd2`
applications. To get the most out of the new capabilities, we encourage you to spend a little bit of
time reading the [rich documentation](https://rich.readthedocs.io/).

### Details

- Breaking Changes
    - Refactored and modernized styling and utility modules:
        - Removed the legacy `table_creator.py` module in favor of `rich` tables (see the
          [rich_tables.py](https://github.com/python-cmd2/cmd2/blob/main/examples/rich_tables.py)
          example for more info)
        - Moved all string-related functions from `utils.py` to a new `string_utils.py` module
            - Removed redundant `string` from some of the names so `quote_string` is now just
              `quote` and `quote_string_if_needed` is now `quote_if_needed`
        - Consolidated all string styling functions from `ansi.py` into `string_utils.py`
        - Replaced all text style enums from `ansi.py` with modern `rich` styles
        - Renamed `ansi.py` to `terminal_utils.py` to better reflect its purpose
    - Dropped support for Python 3.9. `cmd2` now requires Python 3.10 or later
    - Replaced `Settable.get_value()` and `Settable.set_value()` methods with a more Pythonic
      `value` property
    - Removed redundant setting of a parser's `prog` value in the `with_argparser()` decorator, as
      this is now handled centrally in `Cmd._build_parser()`
    - The `auto_load_commands` argument to `cmd2.Cmd.__init__` now defaults to `False`
    - `argparse_custom` module breaking changes:
        - `descriptive_header: str` replaced with `descriptive_headers: Sequence[str | rich.Column]`
            - Applies to parameter name when adding an argument to a parser as well as
              `set_descriptive_headers` and `get_descriptive_headers`
        - `CompletionItem.description: str` changed to
          `CompletionItem.descriptive_data: Sequence[str | rich.Column]`
    - `decorators` module breaking changes:
        - `_set_parser_prog` renamed to `set_parser_prog` (without the leading underscore) and moved
          to `argparse_custom` module
    - Renamed history `--output_file` to `--output-file` to follow common command-line practices
    - `cmd2.Cmd.ppretty` method removed - `rich` has more and better options for pretty printing,
      see the
      [pretty_print.py](https://github.com/python-cmd2/cmd2/blob/main/examples/pretty_print.py)
      example for a demonstration of pretty-printing JSON data

- Enhancements
    - Enhanced all print methods (`poutput()`, `perror()`, `ppaged()`, etc.) to natively render
      `rich` objects, enabling beautiful and complex output
    - Simplified the process for setting a custom parser for `cmd2`'s built-in commands. See the
      [custom_parser.py](https://github.com/python-cmd2/cmd2/blob/main/examples/custom_parser.py)
      example for an updated guide
    - Introduced `Cmd.macro_arg_complete()` for tab-completing macro arguments, with default path
      completion that can be easily customized
    - Added `colors.py` and `styles.py` to provide easy access to `rich` color names and manage
      `cmd2`-specific style definitions using `StrEnum` (see the
      [colors.py](https://github.com/python-cmd2/cmd2/blob/main/examples/color.py) example for a
      demonstration of all colors available to your `cmd2` application)
    - Added ability to create a custom theme for a `cmd2` application using `rich_utils.set_theme`
      (see the [rich_theme.py](https://github.com/python-cmd2/cmd2/blob/main/examples/rich_theme.py)
      example for more info)
    - Consolidated multiple redundant examples into a few more comprehensive ones, see:
        - [argparse_example.py](https://github.com/python-cmd2/cmd2/blob/main/examples/argparse_example.py)
        - [command_sets.py](https://github.com/python-cmd2/cmd2/blob/main/examples/command_sets.py)
        - [getting_started.py](https://github.com/python-cmd2/cmd2/blob/main/examples/getting_started.py)
    - Optimized performance of terminal fixup during command finalization by replacing `stty sane`
      with `termios.tcsetattr`

- Bug Fixes
    - Fixed a redirection bug where `cmd2` could unintentionally overwrite an application's
      `sys.stdout`

- Migration Aids - these will help you iteratively migrate to `cmd2` 3.x in stages
    - Published new [cmd2-ansi](https://pypi.org/project/cmd2-ansi/) module which is a backport of
      the `cmd2.ansi` module present in `cmd2` 2.7.0
    - Published new [cmd2-table](https://pypi.org/project/cmd2-table/) module which is a backport of
      the `cmd2.table_creator` module present in `cmd2` 2.7.0

## 2.7.0 (2025-06-30)

- Enhancements
    - Integrated rich-argparse with cmd2's default argparse help formatter (`Cmd2HelpFormatter`).

## 2.6.2 (2025-06-26)

- Enhancements
    - Added explicit support for free-threaded versions of Python, starting with version 3.14

- Bug Fixes
    - Restored code to set a parser's `prog` value in the `with_argparser` decorator. This is to
      preserve backward compatibility in the `cmd2` 2.0 family. This functionality will be removed
      in `cmd2` 3.0.0.

## 2.6.1 (2025-06-08)

- Bug Fixes
    - Fixed bug that prevented `cmd2` from working with `from __future__ import annotations`

## 2.6.0 (2025-05-31)

- Breaking Change
    - `cmd2` 2.6 supports Python 3.9+ (removed support for Python 3.8)
- Enhancements
    - Added support for Python 3.14
    - Added new `Cmd.ppretty()` method for pretty printing arbitrary Python data structures
    - Clarified help text for `-t`/`--transcript` argument to the `history` command

## 2.5.11 (2025-01-25)

- Bug Fixes
    - Fixed duplicated parameter tables in API documentation.

## 2.5.10 (2025-01-25)

- Bug Fixes
    - Fixed docstring style for MkDocs API documentation so parameters are displayed properly.

## 2.5.9 (2025-01-17)

- Bug Fixes
    - Fixed 'index out of range' error when passing no arguments to an argparse-based command
      function.

## 2.5.8 (2024-12-17)

- Bug Fixes
    - Rolled back undocumented changes to printing functions introduced in 2.5.0.

## 2.5.7 (2024-11-22)

- Bug Fixes
    - Fixed issue where argument parsers for overridden commands were not being created.
    - Fixed issue where `Cmd.ppaged()` was not writing to the passed in destination.

## 2.5.6 (2024-11-14)

- Bug Fixes
    - Fixed type hint for `with_default_category` decorator which caused type checkers to mistype a
      subclass of `CommandSet` as a plain `CommandSet`.

## 2.5.5 (2024-11-13)

- Bug Fixes
    - Fixed type hints for passing a class method to `with_argparser` and `as_subcommand_to`.
    - Fixed issue where `set` command was not always printing a settable's current value.

## 2.5.4 (2024-11-06)

- Bug Fixes
    - Fixed `ZeroDivisionError` in `async_alert()` when `shutil.get_terminal_size().columns` is 0.

## 2.5.3 (2024-11-05)

- Enhancements
    - Changed `CommandSet._cmd` to a read-only property which never returns `None` because it is
      meant to be called after the `CommandSet` is registered. This addresses type checker errors
      that occurred if `CommandSet._cmd` wasn't cast or checked if `None` before use.

## 2.5.2 (2024-11-03)

- Bug Fixes
    - Fixed default `pytest` execution when not using cmd2's custom `invoke` command via
      `inv pytest`

## 2.5.1 (2024-11-02)

- Bug Fixes
    - Fixed readline bug when using `ipy` command with `gnureadline` and Python 3.13

## 2.5.0 (2024-10-23)

- Breaking Change
    - `cmd2` 2.5 supports Python 3.8+ (removed support for Python 3.6 and 3.7)
- Bug Fixes
    - Fixed issue where persistent history file was not saved upon SIGHUP and SIGTERM signals.
    - Multiline commands are no longer fragmented in up-arrow history.
    - Fixed bug where `async_alert()` overwrites readline's incremental and non-incremental search
      prompts.
        - This fix introduces behavior where an updated prompt won't display after an aborted search
          until a user presses Enter. See
          [async_printing.py](https://github.com/python-cmd2/cmd2/blob/main/examples/async_printing.py)
          example for how to handle this case using `Cmd.need_prompt_refresh()` and
          `Cmd.async_refresh_prompt()`.
- Enhancements
    - Removed dependency on `attrs` and replaced with
      [dataclasses](https://docs.python.org/3/library/dataclasses.html)
    - add `allow_clipboard` initialization parameter and attribute to disable ability to add output
      to the operating system clipboard
    - Updated unit tests to be Python 3.13 compliant.
    - Fall back to bz2 compression of history file when lzma is not installed.
    - Added settable called `scripts_add_to_history` which determines whether scripts and pyscripts
      add commands to history.
- Deletions (potentially breaking changes)
    - Removed `apply_style` from `Cmd.pwarning()`.

## 2.4.3 (2023-01-27)

- Bug Fixes
    - Fixed ValueError caused when passing `Cmd.columnize()` strings wider than `display_width`.
- Enhancements
    - Renamed `utils.str_to_bool()` -> `utils.to_bool()`.
    - Enhanced `utils.to_bool()` so that it accepts and converts `bool`, `int`, and `float` in
      addition to `str`.

## 2.4.2 (2022-07-13)

- Enhancements
    - Updated argparse decorator to remove annotations when the docstring is used for a command's
      help text.
    - Updated unit test to be Python 3.11 compliant.

## 2.4.1 (2022-04-13)

- Bug Fixes
    - Fixed value for `ansi.Bg.YELLOW`.
    - Fixed unit tests for `ansi.allow_style`.
- Enhancements
    - `async_alert()` raises a `RuntimeError` if called from the main thread.

## 2.4.0 (2022-02-22)

- Bug Fixes
    - Fixed issue in `ansi.async_alert_str()` which would raise `IndexError` if prompt was blank.
    - Fixed issue where tab completion was quoting argparse flags in some cases.
- Enhancements
    - Added broader exception handling when enabling clipboard functionality via `pyperclip`.
    - Added `PassThroughException` to `__init__.py` imports.
    - cmd2 now uses pyreadline3 when running any version of Python on Windows
    - Improved memory usage in certain use cases of tables (e.g. nested colored tables)
- Deletions (potentially breaking changes)
    - Deleted `cmd2.fg` and `cmd2.bg` which were deprecated in 2.3.0. Use `cmd2.Fg` and `cmd2.Bg`
      instead.

## 2.3.3 (2021-11-29)

- Enhancements
    - Added clearer exception handling to `BorderedTable` and `SimpleTable`.

## 2.3.2 (2021-11-22)

- Bug Fixes
    - Fixed issue where a `ns_provider` could be passed `None` instead of its correct `cmd2.Cmd` or
      `CommandSet` value.

## 2.3.1 (2021-11-18)

- Bug Fixes
    - Fixed issue introduced in 2.3.0 with `AlternatingTable`, `BorderedTable`, and `SimpleTable`
      that caused header alignment settings to be overridden by data alignment settings.
- Enhancements
    - `CompletionItems` now saves the original object from which it creates a string.
    - Using `CompletionItems` as argparse choices is fully supported. `cmd2` patched `argparse` to
      compare input to the original value instead of the `CompletionItems` instance.
    - `ArgparseCompleter` now does the following if a list of `CompletionItems` was created with
      numerical types:
        - Sorts completion hints numerically
        - Right-aligns the left-most column in completion hint table

## 2.3.0 (2021-11-11)

- Bug Fixes
    - Fixed `AttributeError` in `rl_get_prompt()` when prompt is `None`.
    - Fixed bug where using choices on a Settable didn't verify that a valid choice had been
      entered.
    - Fixed bug introduced in cmd2 2.0.0 in which `select()` converts return values to strings. It
      should never have converted return values.
- Enhancements
    - Added settings to Column class which prevent a table from overriding existing styles in header
      and/or data text. This allows for things like nesting an AlternatingTable in another
      AlternatingTable.
    - AlternatingTable no longer automatically applies background color to borders. This was done to
      improve appearance since the background color extended beyond the borders of the table.
    - Added ability to colorize all aspects of `AlternatingTable`, `BorderedTable`, and
      `SimpleTable`.
    - Added support for 8-bit/256-colors with the `cmd2.EightBitFg` and `cmd2.EightBitBg` classes.
    - Added support for 24-bit/RGB colors with the `cmd2.RgbFg` and `cmd2.RgbBg` classes.
    - Removed dependency on colorama.
    - Changed type of `ansi.allow_style` from a string to an `ansi.AllowStyle` Enum class.
- Deprecations
    - Deprecated `cmd2.fg`. Use `cmd2.Fg` instead.
    - Deprecated `cmd2.bg`. Use `cmd2.Bg` instead.
- Breaking Changes
    - To support the color upgrade, all cmd2 colors now inherit from either `ansi.FgColor` or
      `ansi.BgColor`. Therefore, `ansi.style()` no longer accepts colors as strings.

## 2.2.0 (2021-09-14)

- Bug Fixes
    - Fixed extra space appended to each alias by "alias list" command
- Enhancements
    - New function `set_default_ap_completer_type()` allows developer to extend and modify the
      behavior of `ArgparseCompleter`.
    - Added `ArgumentParser.get_ap_completer_type()` and `ArgumentParser.set_ap_completer_type()`.
      These methods allow developers to enable custom tab completion behavior for a given parser by
      using a custom `ArgparseCompleter`-based class.
    - Added `ap_completer_type` keyword arg to `Cmd2ArgumentParser.__init__()` which saves a call to
      `set_ap_completer_type()`. This keyword will also work with `add_parser()` when creating
      subcommands if the base command's parser is a `Cmd2ArgumentParser`.
    - New function `register_argparse_argument_parameter()` allows developers to specify custom
      parameters to be passed to the argparse parser's `add_argument()` method. These parameters
      will become accessible in the resulting argparse Action object when modifying
      `ArgparseCompleter` behavior.
    - Using `SimpleTable` in the output for the following commands to improve appearance.
        - help
        - set (command and tab completion of Settables)
        - alias tab completion
        - macro tab completion
    - Tab completion of `CompletionItems` now includes divider row comprised of `Cmd.ruler`
      character.
    - Removed `--verbose` flag from set command since descriptions always show now.
    - All cmd2 built-in commands now populate `self.last_result`.
    - Argparse tab completer will complete remaining flag names if there are no more positionals to
      complete.
    - Updated `async_alert()` to account for `self.prompt` not matching Readline's current prompt.
- Deletions (potentially breaking changes)
    - Deleted `set_choices_provider()` and `set_completer()` which were deprecated in 2.1.2
- Breaking Changes
    - Renamed `set_default_argument_parser()` to `set_default_argument_parser_type()`

## 2.1.2 (2021-07-05)

- Enhancements
    - Added the following accessor methods for cmd2-specific attributes to the `argparse.Action`
      class
        - `get_choices_callable()`
        - `set_choices_provider()`
        - `set_completer()`
        - `get_descriptive_header()`
        - `set_descriptive_header()`
        - `get_nargs_range()`
        - `set_nargs_range()`
        - `get_suppress_tab_hint()`
        - `set_suppress_tab_hint()`
- Deprecations
    - Now that `set_choices_provider()` and `set_completer()` have been added as methods to the
      `argparse.Action` class, the standalone functions of the same name will be removed in version
      2.2.0. To update to the new convention, do the following:
        - Change `set_choices_provider(action, provider)` to `action.set_choices_provider(provider)`
        - Change `set_completer(action, completer)` to `action.set_completer(completer)`

## 2.1.1 (2021-06-17)

- Bug Fixes
    - Fixed handling of argparse's default options group name which was changed in Python 3.10
- Enhancements
    - Restored `plugins` and `tests_isolated` directories to tarball published to PyPI for `cmd2`
      release

## 2.1.0 (2021-06-14)

- Enhancements
    - Converted persistent history files from pickle to compressed JSON

## 2.0.1 (2021-06-07)

- Bug Fixes
    - Exclude `plugins` and `tests_isolated` directories from tarball published to PyPI for `cmd2`
      release

## 2.0.0 (2021-06-06)

- Bug Fixes
    - Fixed issue where history indexes could get repeated
    - Fixed issue where TableCreator was tossing blank last line
    - Corrected help text for alias command
- Breaking Changes
    - `cmd2` 2.0 supports Python 3.6+ (removed support for Python 3.5)
    - Argparse Completion / Settables
        - Replaced `choices_function` / `choices_method` with `choices_provider`.
        - Replaced `completer_function` / `completer_method` with `completer`.
        - ArgparseCompleter now always passes `cmd2.Cmd` or `CommandSet` instance as the first
          positional argument to choices_provider and completer functions.
    - Moved `basic_complete` from utils into `cmd2.Cmd` class.
    - Moved `CompletionError` to exceptions.py
    - `Namespace.__statement__` has been removed. Use `Namespace.cmd2_statement.get()` instead.
    - Removed `--silent` flag from `alias/macro create` since startup scripts can be run silently.
    - Removed `--with_silent` flag from `alias/macro list` since startup scripts can be run
      silently.
    - Removed `with_argparser_and_unknown_args` since it was deprecated in 1.3.0.
    - Renamed `silent_startup_script` to `silence_startup_script` for clarity.
    - Replaced `cmd2.Cmd.completion_header` with `cmd2.Cmd.formatted_completions`. See Enhancements
      for description of this new class member.
    - Settables now have new initialization parameters. It is now a required parameter to supply the
      reference to the object that holds the settable attribute. `cmd2.Cmd.settables` is no longer a
      public dict attribute - it is now a property that aggregates all Settables across all
      registered CommandSets.
    - Failed transcript testing now sets self.exit_code to 1 instead of -1.
    - Renamed `use_ipython` keyword parameter of `cmd2.Cmd.__init__()` to `include_ipy`.
    - `py` command is only enabled if `include_py` parameter is `True`. See Enhancements for a
      description of this parameter.
    - Removed ability to run Python commands from the command line with `py`. Now `py` takes no
      arguments and just opens an interactive Python shell.
    - Changed default behavior of `runcmds_plus_hooks()` to not stop when Ctrl-C is pressed and
      instead run the next command in its list.
    - Removed `cmd2.Cmd.quit_on_sigint` flag, which when `True`, quit the application when Ctrl-C
      was pressed at the prompt.
    - The history bug fix resulted in structure changes to the classes in `cmd2.history`. Therefore,
      persistent history files created with versions older than 2.0.0 are not compatible.
- Enhancements
    - Added support for custom tab completion and up-arrow input history to `cmd2.Cmd2.read_input`.
      See [read_input.py](https://github.com/python-cmd2/cmd2/blob/main/examples/read_input.py) for
      an example.
    - Added `cmd2.exceptions.PassThroughException` to raise unhandled command exceptions instead of
      printing them.
    - Added support for ANSI styles and newlines in tab completion results using
      `cmd2.Cmd.formatted_completions`. `cmd2` provides this capability automatically if you return
      argparse completion matches as `CompletionItems`.
    - Settables enhancements:
        - Settables may be optionally scoped to a CommandSet. Settables added to CommandSets will
          appear when a CommandSet is registered and disappear when a CommandSet is unregistered.
          Optionally, scoped Settables may have a prepended prefix.
        - Settables now allow changes to be applied to any arbitrary object attribute. It no longer
          needs to match an attribute added to the cmd2 instance itself.
    - Raising `SystemExit` or calling `sys.exit()` in a command or hook function will set
      `self.exit_code` to the exit code used in those calls. It will also result in the command loop
      stopping.
    - ipy command now includes all of `self.py_locals` in the IPython environment
    - Added `include_py` keyword parameter to `cmd2.Cmd.__init__()`. If `False`, then the `py`
      command will not be available. Defaults to `False`. `run_pyscript` is not affected by this
      parameter.
    - Made the amount of space between columns in a SimpleTable configurable
    - On POSIX systems, shell commands and processes being piped to are now run in the user's
      preferred shell instead of /bin/sh. The preferred shell is obtained by reading the SHELL
      environment variable. If that doesn't exist or is empty, then /bin/sh is used.
    - Changed `cmd2.Cmd._run_editor()` to the public method `cmd2.Cmd.run_editor()`

## 1.5.0 (2021-01-31)

- Bug Fixes
    - Fixed bug where setting `always_show_hint=True` did not show a hint when completing
      `Settables`
    - Fixed bug in editor detection logic on Linux systems that do not have `which`
    - Fixed bug in table creator where column headers with tabs would result in an incorrect width
      calculation
    - Fixed `FileNotFoundError` which occurred when running `history --clear` and no history file
      existed.
- Enhancements
    - Added `silent_startup_script` option to `cmd2.Cmd.__init__()`. If `True`, then the startup
      script's output will be suppressed. Anything written to stderr will still display.
    - cmd2 now uses pyreadline3 when running Python 3.8 or greater on Windows
- Notes
    - This is the last release planned to support Python 3.5

## 1.4.0 (2020-11-11)

- Bug Fixes
    - Fixed tab completion crash on Windows
- Enhancements
    - Changed how multiline doc string help is formatted to match style of other help messages

## 1.3.11 (2020-10-01)

- Bug Fixes
    - Fixed issue where quoted redirectors and terminators in aliases and macros were not being
      restored when read from a startup script.
    - Fixed issue where instantiating more than one cmd2-based class which uses the
      `@as_subcommand_to` decorator resulted in duplicated help text in the base command the
      subcommands belong to.

## 1.3.10 (2020-09-17)

- Enhancements
    - Added user-settable option called `always_show_hint`. If True, then tab completion hints will
      always display even when tab completion suggestions print. Arguments whose help or hint text
      is suppressed will not display hints even when this setting is True.
    - argparse tab completion now groups flag names which run the same action. Optional flags are
      wrapped in brackets like it is done in argparse usage text.
    - default category decorators are now heritable by default and will propagate the category down
      the class hierarchy until overridden. There's a new optional flag to set heritable to false.
    - Added `--silent` flag to `alias/macro create`. If used, then no confirmation message will be
      printed when aliases and macros are created or overwritten.
    - Added `--with_silent` flag to `alias/macro list`. Use this option when saving to a startup
      script that should silently create aliases and macros.
- Bug Fixes
    - Fixed issue where flag names weren't always sorted correctly in argparse tab completion

## 1.3.9 (2020-09-03)

- Breaking Changes
    - `CommandSet.on_unregister()` is now called as first step in unregistering a `CommandSet` and
      not the last. `CommandSet.on_unregistered()` is now the last step.
- Enhancements
    - Added `CommandSet.on_registered()`. This is called by `cmd2.Cmd` after a `CommandSet` is
      registered and all its commands have been added to the CLI.
    - Added `CommandSet.on_unregistered()`. This is called by `cmd2.Cmd` after a `CommandSet` is
      unregistered and all its commands have been removed from the CLI.

## 1.3.8 (2020-08-28)

- Bug Fixes
    - Fixed issue where subcommand added with `@as_subcommand_to` decorator did not display help
      when called with `-h/--help`.
- Enhancements
    - `add_help=False` no longer has to be passed to parsers used in `@as_subcommand_to` decorator.
      Only pass this if your subcommand should not have the `-h/--help` help option (as stated in
      argparse documentation).

## 1.3.7 (2020-08-27)

- Bug Fixes
    - Fixes an issue introduced in 1.3.0 with processing command strings containing
      terminator/separator character(s) that are manually passed to a command that uses argparse.

## 1.3.6 (2020-08-27)

- Breaking changes
    - The functions cmd2 adds to Namespaces (`get_statement()` and `get_handler()`) are now
      `Cmd2AttributeWrapper` objects named `cmd2_statement` and `cmd2_handler`. This makes it easy
      to filter out which attributes in an `argparse.Namespace` were added by `cmd2`.
- Deprecations
    - `Namespace.__statement__` will be removed in `cmd2` 2.0.0. Use
      `Namespace.cmd2_statement.get()` going forward.

## 1.3.5 (2020-08-25)

- Bug Fixes
    - Fixed `RecursionError` when printing an `argparse.Namespace` caused by custom attribute cmd2
      was adding
- Enhancements
    - Added `get_statement()` function to `argparse.Namespace` which returns `__statement__`
      attribute

## 1.3.4 (2020-08-20)

- Bug Fixes
    - Fixed `AttributeError` when `CommandSet` that uses `as_subcommand_to` decorator is loaded
      during `cmd2.Cmd.__init__()`.
- Enhancements
    - Improved exception messages when using mock without `spec=True`. See
      [testing](https://cmd2.readthedocs.io/en/latest/testing.html) documentation for more details
      on testing cmd2-based applications with mock.

## 1.3.3 (2020-08-13)

- Breaking changes
    - CommandSet command functions (do*, complete*, help\_) will no longer have the cmd2 app passed
      in as the first parameter after `self` since this is already a class member.
    - Renamed `install_command_set()` and `uninstall_command_set()` to `register_command_set()` and
      `unregister_command_set()` for better name consistency.
- Bug Fixes
    - Fixed help formatting bug in `Cmd2ArgumentParser` when `metavar` is a tuple
    - Fixed tab completion bug when using `CompletionItem` on an argument whose `metavar` is a tuple
    - Added explicit testing against python 3.5.2 for Ubuntu 16.04, and 3.5.3 for Debian 9
    - Added fallback definition of typing.Deque (taken from 3.5.4)
    - Removed explicit type hints that fail due to a bug in 3.5.2 favoring comment-based hints
      instead
    - When passing a ns_provider to an argparse command, will now attempt to resolve the correct
      CommandSet instance for self. If not, it'll fall back and pass in the cmd2 app
- Other
    - Added missing doc-string for new cmd2.Cmd **init** parameters introduced by CommandSet
      enhancement

## 1.3.2 (2020-08-10)

- Bug Fixes
    - Fixed `prog` value of subcommands added with `as_subcommand_to()` decorator.
    - Fixed missing settings in subcommand parsers created with `as_subcommand_to()` decorator.
      These settings include things like description and epilog text.
    - Fixed issue with CommandSet auto-discovery only searching direct sub-classes
- Enhancements
    - Added functions to fetch registered CommandSets by type and command name

## 1.3.1 (2020-08-06)

- Bug Fixes
    - Fixed issue determining whether an argparse completer function required a reference to a
      containing CommandSet. Also resolves issues determining the correct CommandSet instance when
      calling the argparse argument completer function. Manifested as a TypeError when using
      `cmd2.Cmd.path_complete` as a completer for an argparse-based command defined in a CommandSet

## 1.3.0 (2020-08-04)

- Enhancements
    - Added CommandSet - Enables defining a separate loadable module of commands to
      register/unregister with your cmd2 application.
- Other
    - Marked with_argparser_and_unknown_args pending deprecation and consolidated implementation
      into with_argparser

## 1.2.1 (2020-07-14)

- Bug Fixes
    - Relax minimum version of `importlib-metadata` to >= 1.6.0 when using Python < 3.8

## 1.2.0 (2020-07-13)

- Bug Fixes
    - Fixed `typing` module compatibility issue with Python 3.5 prior to 3.5.4
- Enhancements
    - Switched to getting version using `importlib.metadata` instead of using `pkg_resources`
        - Improves `cmd2` application launch time on systems that have a lot of Python packages on
          `sys.path`
        - Added dependency on `importlib_metadata` when running on versions of Python prior to 3.8

## 1.1.0 (2020-06-06)

- Bug Fixes
    - Fixed issue where subcommand usage text could contain a subcommand alias instead of the actual
      name
    - Fixed bug in `ArgparseCompleter` where `fill_width` could become negative if `token_width` was
      large relative to the terminal width.
- Enhancements
    - Made `ipy` consistent with `py` in the following ways
        - `ipy` returns whether any of the commands run in it returned True to stop command loop
        - `Cmd.in_pyscript()` returns True while in `ipy`.
        - Starting `ipy` when `Cmd.in_pyscript()` is already True is not allowed.
    - `with_argument_list`, `with_argparser`, and `with_argparser_and_unknown_args` wrappers now
      pass `kwargs` through to their wrapped command function.
    - Added `table_creator` module for creating richly formatted tables. This module is in beta and
      subject to change.
        - See [table_creation](https://cmd2.readthedocs.io/en/latest/features/table_creation.html)
          documentation for an overview.
        - See
          [table_creation.py](https://github.com/python-cmd2/cmd2/blob/main/examples/table_creation.py)
          for an example.
    - Added the following exceptions to the public API
        - `SkipPostcommandHooks` - Custom exception class for when a command has a failure bad
          enough to skip post command hooks, but not bad enough to print the exception to the user.
        - `Cmd2ArgparseError` - A `SkipPostcommandHooks` exception for when a command fails to parse
          its arguments. Normally argparse raises a `SystemExit` exception in these cases. To avoid
          stopping the command loop, catch the `SystemExit` and raise this instead. If you still
          need to run post command hooks after parsing fails, just return instead of raising an
          exception.
    - Added explicit handling of `SystemExit`. If a command raises this exception, the command loop
      will be gracefully stopped.

## 1.0.2 (2020-04-06)

- Bug Fixes
    - Ctrl-C now stops a running text script instead of just the current `run_script` command
- Enhancements
    - `do_shell()` now saves the return code of the command it runs in `self.last_result` for use in
      pyscripts

## 1.0.1 (2020-03-13)

- Bug Fixes
    - Fixed issue where postcmd hooks were running after an `argparse` exception in a command.

## 1.0.0 (2020-03-01)

- Enhancements
    - The documentation at [cmd2.rftd.io](https://cmd2.readthedocs.io) received a major overhaul
- Other
    - Moved [categorize](https://cmd2.readthedocs.io/en/latest/api/utils.html#miscellaneous) utility
      function from \* \*decorators** module to **utils\*\* module
- Notes
    - Now that the 1.0 release is out, `cmd2` intends to follow
      [Semantic Versioning](https://semver.org)

## 0.10.1 (2020-02-19)

- Bug Fixes
    - Corrected issue where the actual new value was not always being printed in do_set. This
      occurred in cases where the typed value differed from what the setter had converted it to.
    - Fixed bug where ANSI style sequences were not correctly handled in `utils.truncate_line()`.
    - Fixed bug where pyscripts could edit `cmd2.Cmd.py_locals` dictionary.
    - Fixed bug where cmd2 set `sys.path[0]` for a pyscript to cmd2's working directory instead of
      the script file's directory.
    - Fixed bug where `sys.path` was not being restored after a pyscript ran.
- Enhancements
    - Renamed set command's `-l/--long` flag to `-v/--verbose` for consistency with help and history
      commands.
    - Setting the following pyscript variables:
        - `__name__`: **main**
        - `__file__`: script path (as typed, ~ will be expanded)
    - Only tab complete after redirection tokens if redirection is allowed
    - Made `CompletionError` exception available to non-argparse tab completion
    - Added `apply_style` to `CompletionError` initializer. It defaults to True, but can be set to
      False if you don't want the error text to have `ansi.style_error()` applied to it when
      printed.
- Other
    - Removed undocumented `py run` command since it was replaced by `run_pyscript` a while ago
    - Renamed `AutoCompleter` to `ArgparseCompleter` for clarity
    - Custom `EmptyStatement` exception is no longer part of the documented public API
- Notes
    - This is a beta release leading up to the 1.0.0 release
    - We intend no more breaking changes prior to 1.0.0
        - Just bug fixes, documentation updates, and enhancements

## 0.10.0 (2020-02-07)

- Enhancements
    - Changed the default help text to make `help -v` more discoverable
    - **set** command now supports tab completion of values
    - Added `add_settable()` and `remove_settable()` convenience methods to update `self.settable`
      dictionary
    - Added convenience `ansi.fg` and `ansi.bg` enums of foreground and background colors
        - `ansi.style()` `fg` argument can now either be of type `str` or `ansi.fg`
        - `ansi.style()` `bg` argument can now either be of type `str` or `ansi.bg`
        - This supports IDE auto-completion of color names
        - The enums also support
            - `f-strings` and `format()` calls (e.g. `"{}hello{}".format(fg.blue, fg.reset)`)
            - string concatenation (e.g. `fg.blue + "hello" + fg.reset`)
- Breaking changes
    - Renamed `locals_in_py` attribute of `cmd2.Cmd` to `self_in_py`
    - The following public attributes of `cmd2.Cmd` are no longer settable at runtime by default:
        - `continuation_prompt`
        - `self_in_py`
        - `prompt`
    - `self.settable` changed to `self.settables`
        - It is now a Dict[str, Settable] instead of Dict[str, str]
        - setting onchange callbacks have a new method signature and must be added to the Settable
          instance in order to be called
    - Removed `cast()` utility function
    - Removed `ansi.FG_COLORS` and `ansi.BG_COLORS` dictionaries
        - Replaced with `ansi.fg` and `ansi.bg` enums providing similar but improved functionality
- Notes
    - This is an alpha release leading up to the 1.0.0 release
    - We intend no more breaking changes prior to 1.0.0
        - Just bug fixes, documentation updates, and enhancements

## 0.9.25 (2020-01-26)

- Enhancements
    - Reduced what gets put in package downloadable from PyPI (removed irrelevant CI config files
      and such)

## 0.9.24 (2020-01-23)

- Enhancements
    - Flushing stderr when setting the window title and printing alerts for better responsiveness in
      cases where stderr is not unbuffered.
    - Added function to truncate a single line to fit within a given display width.
      `cmd2.utils.truncate_line` supports characters with display widths greater than 1 and ANSI
      style sequences.
    - Added line truncation support to `cmd2.utils` text alignment functions.
    - Added support for Python 3.9 alpha

## 0.9.23 (2020-01-09)

- Bug Fixes
    - Fixed bug where startup script containing a single quote in its file name was incorrectly
      quoted
    - Added missing implicit dependency on `setuptools` due to build with `setuptools_scm`
- Enhancements
    - Added dim text style support via `style()` function and `ansi.INTENSITY_DIM` setting.
- Breaking changes
    - Renamed the following `ansi` members for accuracy in what types of ANSI escape sequences are
      handled
        - `ansi.allow_ansi` -> `ansi.allow_style`
        - `ansi.ansi_safe_wcswidth()` -> `ansi.style_aware_wcswidth()`
        - `ansi.ansi_aware_write()` -> `ansi.style_aware_write()`
    - Renamed the following `ansi` members for clarification
        - `ansi.BRIGHT` -> `ansi.INTENSITY_BRIGHT`
        - `ansi.NORMAL` -> `ansi.INTENSITY_NORMAL`

## 0.9.22 (2019-12-09)

- Bug Fixes
    - Fixed bug where a redefined `ansi.style_error` was not being used in all `cmd2` files
- Enhancements
    - Enabled line buffering when redirecting output to a file
    - Added `align_left()`, `align_center()`, and `align_right()` to utils.py. All 3 of these
      functions support ANSI escape sequences and characters with display widths greater than 1.
      They wrap `align_text()` which is also in utils.py.

## 0.9.21 (2019-11-26)

- Bug Fixes
    - Fixed bug where pipe processes were not being stopped by Ctrl-C
    - Added exception handling to account for non-standard Python environments in which readline is
      not loaded dynamically from a shared library file
- Enhancements
    - Added `read_input()` function that is used to read from stdin. Unlike the Python built-in
      `input()`, it also has an argument to disable tab completion while input is being entered.
    - Added capability to override the argument parser class used by cmd2 built-in commands. See
      override_parser.py example for more details.
    - Added `end` argument to `pfeedback()` to be consistent with the other print functions like
      `poutput()`.
    - Added `apply_style` to `pwarning()`.
- Breaking changes
    - For consistency between all the print functions:
        - Made `end` and `chop` keyword-only arguments of `ppaged()`
        - `end` is always added to message in `ppaged()`

## 0.9.20 (2019-11-12)

- Bug Fixes
    - Fixed bug where setting `use_ipython` to False removed ipy command from the entire `cmd2.Cmd`
      class instead of just the instance being created
    - Fix bug where cmd2 ran 'stty sane' command when stdin was not a terminal
- Enhancements
    - Send all startup script paths to run_script. Previously we didn't do this if the file was
      empty, but that showed no record of the run_script command in history.
    - Made it easier for developers to override `edit` command by having `do_history` no longer call
      `do_edit`. This also removes the need to exclude `edit` command from history list.
    - It is no longer necessary to set the `prog` attribute of an argparser with subcommands. cmd2
      now automatically sets the prog value of it and all its subparsers so that all usage
      statements contain the top level command name and not sys.argv[0].
- Breaking changes
    - Some constants were moved from cmd2.py to constants.py
    - cmd2 command decorators were moved to decorators.py. If you were importing them via cmd2's
      \_\_init\_\_.py, then there will be no issues.

## 0.9.19 (2019-10-14)

- Bug Fixes
    - Fixed `ValueError` exception which could occur when an old format persistent history file is
      loaded with new `cmd2`
- Enhancements
    - Improved displaying multiline CompletionErrors by indenting all lines

## 0.9.18 (2019-10-01)

- Bug Fixes
    - Fixed bug introduced in 0.9.17 where help functions for hidden and disabled commands were not
      being filtered out as help topics
- Enhancements
    - `AutoCompleter` now handles argparse's mutually exclusive groups. It will not tab complete
      flag names or positionals for already completed groups. It also will print an error if you try
      tab completing a flag's value if the flag belongs to a completed group.
    - `AutoCompleter` now uses the passed-in parser's help formatter to generate hint text. This
      gives help and hint text for an argument consistent formatting.

## 0.9.17 (2019-09-23)

- Bug Fixes
    - Fixed a bug when using WSL when all Windows paths have been removed from $PATH
    - Fixed a bug when running a cmd2 application on Linux without Gtk libraries installed
- Enhancements
    - No longer treating empty text scripts as an error condition
    - Allow dynamically extending a `cmd2.Cmd` object instance with a `do_xxx` method at runtime
    - Choices/Completer functions can now be passed a dictionary that maps command-line tokens to
      their argparse argument. This is helpful when one argument determines what is tab completed
      for another argument. If these functions have an argument called `arg_tokens`, then
      AutoCompleter will automatically pass this dictionary to them.
    - Added CompletionError class that can be raised during argparse-based tab completion and
      printed to the user
    - Added the following convenience methods
        - `Cmd.in_script()` - return whether a text script is running
        - `Cmd.in_pyscript()` - return whether a pyscript is running

## 0.9.16 (2019-08-07)

- Bug Fixes
    - Fixed inconsistent parsing/tab completion behavior based on the value of `allow_redirection`.
      This flag is only meant to be a security setting that prevents redirection of stdout and
      should not alter parsing logic.
- Enhancements
    - Raise `TypeError` if trying to set choices/completions on argparse action that accepts no
      arguments
    - Create directory for the persistent history file if it does not already exist
    - Added `set_choices_function()`, `set_choices_method()`, `set_completer_function()`, and
      `set_completer_method()` to support cases where this functionality needs to be added to an
      argparse action outside of the normal `parser.add_argument()` call.
- Breaking Changes
    - Aliases and macros can no longer have the same name as a command

## 0.9.15 (2019-07-24)

- Bug Fixes
    - Fixed exception caused by tab completing after an invalid subcommand was entered
    - Fixed bug where `history -v` was sometimes showing raw and expanded commands when they weren't
      different
    - Fixed bug where multiline commands were having leading and ending spaces stripped. This would
      mess up quoted strings that crossed multiple lines.
    - Fixed a bug when appending to the clipboard where contents were in reverse order
    - Fixed issue where run_pyscript failed if the script's filename had 2 or more consecutive
      spaces
    - Fixed issue where completer function of disabled command would still run
- Enhancements
    - Greatly simplified using argparse-based tab completion. The new interface is a complete
      overhaul that breaks the previous way of specifying completion and choices functions. See
      header of
      [argparse_custom.py](https://github.com/python-cmd2/cmd2/blob/main/cmd2/argparse_custom.py)
      for more information.
    - Enabled tab completion on multiline commands
- **Renamed Commands Notice**
    - The following commands were renamed in the last release and have been removed in this release
        - `load` - replaced by `run_script`
        - `_relative_load` - replaced by `_relative_run_script`
        - `pyscript` - replaced by `run_pyscript`
    - We apologize for any inconvenience, but the new names are more self-descriptive
        - Lots of end users were confused particularly about what exactly `load` should be loading
- Breaking Changes
    - Restored `cmd2.Cmd.statement_parser` to be a public attribute (no underscore)
        - Since it can be useful for creating
          [post-parsing hooks](https://cmd2.readthedocs.io/en/latest/features/hooks.html#postparsing-hooks)
    - Completely overhauled the interface for adding tab completion to argparse arguments. See
      enhancements for more details.
    - `ACArgumentParser` is now called `Cmd2ArgumentParser`
    - Moved `basic_complete` to utils.py
    - Made optional arguments on the following completer methods keyword-only: `delimiter_complete`,
      `flag_based_complete`, `index_based_complete`, `path_complete`, `shell_cmd_complete`
    - Renamed history option from `--output-file` to `--output_file`
    - Renamed `matches_sort_key` to `default_sort_key`. This value determines the default sort
      ordering of string results like alias, command, category, macro, settable, and shortcut names.
      Unsorted tab completion results also are sorted with this key. Its default value
      (ALPHABETICAL_SORT_KEY) performs a case-insensitive alphabetical sort, but it can be changed
      to a natural sort by setting the value to NATURAL_SORT_KEY.
    - `StatementParser` now expects shortcuts to be passed in as dictionary. This eliminates the
      step of converting the shortcuts dictionary into a tuple before creating `StatementParser`.
    - Renamed `Cmd.pyscript_name` to `Cmd.py_bridge_name`
    - Renamed `Cmd.pystate` to `Cmd.py_locals`
    - Renamed `PyscriptBridge` to `PyBridge`

## 0.9.14 (2019-06-29)

- Enhancements
    - Added support for and testing with Python 3.8, starting with 3.8 beta
    - Improved information displayed during transcript testing
    - Added `ansi` module with functions and constants to support ANSI escape sequences which are
      used for things like applying style to text
    - Added support for applying styles (color, bold, underline) to text via `style()` function in
      `ansi` module
    - Added default styles to ansi.py for printing `success`, `warning`. and `error` text. These are
      the styles used by cmd2 and can be overridden to match the color scheme of your application.
    - Added `ansi_aware_write()` function to `ansi` module. This function takes into account the
      value of `allow_ansi` to determine if ANSI escape sequences should be stripped when not
      writing to a tty. See documentation for more information on the `allow_ansi` setting.
- Breaking Changes
    - Python 3.4 reached its [end of life](https://www.python.org/dev/peps/pep-0429/) on 2019-03-18
      and is no longer supported by `cmd2`
        - If you need to use Python 3.4, you should pin your requirements to use `cmd2` 0.9.13
    - Made lots of changes to minimize the public API of the `cmd2.Cmd` class
        - Attributes and methods we do not intend to be public now all begin with an underscore
        - We make no API stability guarantees about these internal functions
    - Split `perror` into 2 functions:
        - `perror` - print a message to sys.stderr
        - `pexcept` - print Exception message to sys.stderr. If debug is true, print exception
          traceback if one exists
    - Signature of `poutput` and `perror` significantly changed
        - Removed color parameters `color`, `err_color`, and `war_color` from `poutput` and `perror`
            - See the docstrings of these methods or the
              [cmd2 docs](https://cmd2.readthedocs.io/en/latest/features/generating_output.html) for
              more info on applying styles to output messages
        - `end` argument is now keyword-only and cannot be specified positionally
        - `traceback_war` no longer exists as an argument since it isn't needed now that `perror`
          and `pexcept` exist
    - Moved `cmd2.Cmd.colors` to ansi.py and renamed it to `allow_ansi`. This is now an
      application-wide setting.
    - Renamed the following constants and moved them to ansi.py
        - `COLORS_ALWAYS` --> `ANSI_ALWAYS`
        - `COLORS_NEVER` --> `ANSI_NEVER`
        - `COLORS_TERMINAL` --> `ANSI_TERMINAL`
- **Renamed Commands Notice**
    - The following commands have been renamed. The old names will be supported until the next
      release.
        - `load` --> `run_script`
        - `_relative_load` --> `_relative_run_script`
        - `pyscript` --> `run_pyscript`

## 0.9.13 (2019-06-14)

- Bug Fixes
    - Fixed issue where the wrong terminator was being appended by
      `Statement.expanded_command_line()`
    - Fixed issue where aliases and macros could not contain terminator characters in their values
    - History now shows what was typed for macros and not the resolved value by default. This is
      consistent with the behavior of aliases. Use the `expanded` or `verbose` arguments to
      `history` to see the resolved value for the macro.
    - Fixed parsing issue in case where output redirection appears before a pipe. In that case, the
      pipe was given precedence even though it appeared later in the command.
    - Fixed issue where quotes around redirection file paths were being lost in
      `Statement.expanded_command_line()`
    - Fixed a bug in how line numbers were calculated for transcript testing
    - Fixed issue where `_cmdloop()` suppressed exceptions by returning from within its `finally`
      code
    - Fixed UnsupportedOperation on fileno error when a shell command was one of the commands run
      while generating a transcript
    - Fixed bug where history was displaying expanded multiline commands when -x was not specified
- Enhancements
    - **Added capability to chain pipe commands and redirect their output (e.g. !ls -l | grep user |
      wc -l > out.txt)**
    - `pyscript` limits a command's stdout capture to the same period that redirection does.
      Therefore output from a command's postparsing and finalization hooks isn't saved in the StdSim
      object.
    - `StdSim.buffer.write()` now flushes when the wrapped stream uses line buffering and the bytes
      being written contain a newline or carriage return. This helps when `pyscript` is echoing the
      output of a shell command since the output will print at the same frequency as when the
      command is run in a terminal.
    - **ACArgumentParser** no longer prints complete help text when a parsing error occurs since
      long help messages scroll the actual error message off the screen.
    - Exceptions occurring in tab completion functions are now printed to stderr before returning
      control back to readline. This makes debugging a lot easier since readline suppresses these
      exceptions.
    - Added support for custom Namespaces in the argparse decorators. See description of
      `ns_provider` argument for more information.
    - Transcript testing now sets the `exit_code` returned from `cmdloop` based on Success/Failure
    - The history of entered commands previously was saved using the readline persistence mechanism,
      and only persisted if you had readline installed. Now history is persisted independent of
      readline; user input from previous invocations of `cmd2` based apps now shows in the `history`
      command.
    - Text scripts now run immediately instead of adding their commands to `cmdqueue`. This allows
      easy capture of the entire script's output.
    - Added member to `CommandResult` called `stop` which is the return value of `onecmd_plus_hooks`
      after it runs the given command line.
- Breaking changes
    - Replaced `unquote_redirection_tokens()` with `unquote_specific_tokens()`. This was to support
      the fix that allows terminators in alias and macro values.
    - Changed `Statement.pipe_to` to a string instead of a list
    - `preserve_quotes` is now a keyword-only argument in the argparse decorators
    - Refactored so that `cmd2.Cmd.cmdloop()` returns the `exit_code` instead of a call to
      `sys.exit()` It is now application developer's responsibility to treat the return value from
      `cmdloop()` accordingly
    - Only valid commands are persistent in history between invocations of `cmd2` based apps.
      Previously all user input was persistent in history. If readline is installed, the history
      available with the up and down arrow keys (readline history) may not match that shown in the
      `history` command, because `history` only tracks valid input, while readline history captures
      all input.
    - History is now persisted in a binary format, not plain text format. Previous history files are
      destroyed on first launch of a `cmd2` based app of version 0.9.13 or higher.
    - HistoryItem class is no longer a subclass of `str`. If you are directly accessing the
      `.history` attribute of a `cmd2` based app, you will need to update your code to use
      `.history.get(1).statement.raw` instead.
    - Removed internally used `eos` command that was used to keep track of when a text script's
      commands ended
    - Removed `cmd2` member called `_STOP_AND_EXIT` since it was just a boolean value that should
      always be True
    - Removed `cmd2` member called `_should_quit` since `PyBridge` now handles this logic
    - Removed support for `cmd.cmdqueue`
    - `allow_cli_args` is now an argument to **init** instead of a `cmd2` class member
- **Python 3.4 EOL notice**
    - Python 3.4 reached its [end of life](https://www.python.org/dev/peps/pep-0429/) on 2019-03-18
    - This is the last release of `cmd2` which will support Python 3.4

## 0.9.12 (2019-04-22)

- Bug Fixes
    - Fixed a bug in how redirection and piping worked inside `py` or `pyscript` commands
    - Fixed bug in `async_alert` where it didn't account for prompts that contained newline
      characters
    - Fixed path completion case when CWD is just a slash. Relative path matches were incorrectly
      prepended with a slash.
- Enhancements
    - Added ability to include command name placeholders in the message printed when trying to run a
      disabled command.
        - See docstring for `disable_command()` or `disable_category()` for more details.
    - Added instance attributes to customize error messages without having to override methods.
      These messages can also be colored. _ `help_error` - the error that prints when no help
      information can be found _ `default_error` - the error that prints when a non-existent command
      is run
    - The `with_argparser` decorators now add the Statement object created when parsing the command
      line to the `argparse.Namespace` object they pass to the `do_*` methods. It is stored in an
      attribute called `__statement__`. This can be useful if a command function needs to know the
      command line for things like logging.
    - Added a `-t` option to the `load` command for automatically generating a transcript based on a
      script file
    - When in a **pyscript**, the stdout and stderr streams of shell commands and processes being
      piped to are now captured and included in the `CommandResult` structure.
- Potentially breaking changes
    - The following commands now write to stderr instead of stdout when printing an error. This will
      make catching errors easier in pyscript. _ `do_help()` - when no help information can be found
      _ `default()` - in all cases since this is called when an invalid command name is run \*
      `_report_disabled_command_usage()` - in all cases since this is called when a disabled command
      is run
    - Removed \*\*\* from beginning of error messages printed by `do_help()` and `default()`
    - Significantly refactored `cmd.Cmd` class so that all class attributes got converted to
      instance attributes, also:
        - Added `allow_redirection`, `terminators`, `multiline_commands`, and `shortcuts` as
          optional arguments to `cmd2.Cmd.__init__()`
        - A few instance attributes were moved inside `StatementParser` and properties were created
          for accessing them
    - `self.pipe_proc` is now called `self.cur_pipe_proc_reader` and is a `ProcReader` class.
    - Shell commands and commands being piped to while in a _pyscript_ will function as if their
      output is going to a pipe and not a tty. This was necessary to be able to capture their
      output.
    - Removed `reserved_words` class attribute due to lack of use
    - Removed `keywords` instance attribute due to lack of use

## 0.9.11 (2019-03-13)

- Bug Fixes
    - Fixed bug in how **history** command deals with multiline commands when output to a script
    - Fixed a bug when the `with_argument_list` decorator is called with the optional
      `preserve_quotes` argument
    - Fix bug in `perror()` where it would try to print an exception Traceback even if none existed
- Enhancements
    - Improvements to the **history** command
        - Simplified the display format and made it more similar to **bash**
        - Added **-x**, **--expanded** flag
            - output expanded commands instead of entered command (expands aliases, macros, and
              shortcuts)
        - Added **-v**, **--verbose** flag
            - display history and include expanded commands if they differ from the typed command
        - Added support for negative indices
    - Added `matches_sort_key` to override the default way tab completion matches are sorted
    - Added `StdSim.pause_storage` member which when True will cause `StdSim` to not save the output
      sent to it. See documentation for `CommandResult` in `pyscript_bridge.py` for reasons pausing
      the storage can be useful.
    - Added ability to disable/enable individual commands and entire categories of commands. When a
      command is disabled, it will not show up in the help menu or tab complete. If a user tries to
      run the command or call help on it, a command-specific message supplied by the developer will
      be printed. The following commands were added to support this feature.
        - `enable_command()`
        - `enable_category()`
        - `disable_command()`
        - `disable_category()`
- Potentially breaking changes
    - Made `cmd2_app` a positional and required argument of `AutoCompleter` since certain
      functionality now requires that it can't be `None`.
    - `AutoCompleter` no longer assumes `CompletionItem` results are sorted. Therefore you should
      follow the `cmd2` convention of setting `self.matches_sorted` to True before returning the
      results if you have already sorted the `CompletionItem` list. Otherwise it will be sorted
      using `self.matches_sort_key`.
    - Removed support for bash completion since this feature had slow performance. Also it relied on
      `AutoCompleter` which has since developed a dependency on `cmd2` methods.
    - Removed ability to call commands in `pyscript` as if they were functions (e.g. `app.help()`)
      in favor of only supporting one `pyscript` interface. This simplifies future maintenance.
    - No longer supporting C-style comments. Hash (#) is the only valid comment marker.
    - No longer supporting comments embedded in a command. Only command line input where the first
      non-whitespace character is a # will be treated as a comment. This means any # character
      appearing later in the command will be treated as a literal. The same applies to a # in the
      middle of a multiline command, even if it is the first character on a line. _ \# this is a
      comment _ this # is not a comment

## 0.9.10 (2019-02-22)

- Bug Fixes
    - Fixed unit test that hangs on Windows

## 0.9.9 (2019-02-21)

- Bug Fixes
    - Fixed bug where the `set` command was not tab completing from the current `settable`
      dictionary.
- Enhancements
    - Changed edit command to use do_shell() instead of calling os.system()

## 0.9.8 (2019-02-06)

- Bug Fixes
    - Fixed issue with echoing strings in StdSim. Because they were being sent to a binary buffer,
      line buffering was being ignored.
- Enhancements
    - Made quit() and exit() functions available to scripts run with pyscript. This allows those
      scripts to exit back to the console's prompt instead of exiting the whole application.

## 0.9.7 (2019-01-08)

- Bug Fixes
    - Fixed bug when user chooses a zero or negative index when calling `Cmd.select()`
    - Restored behavior where `cmd_echo` always starts as False in a py script. This was broken in
      0.9.5.
- Enhancements
    - **cmdloop** now only attempts to register a custom signal handler for SIGINT if running in the
      main thread
    - commands run as a result of `default_to_shell` being **True** now run via `do_shell()` and are
      saved to history.
    - Added more tab completion to pyscript command.
- Deletions (potentially breaking changes)
    - Deleted `Cmd.colorize()` and `Cmd._colorcodes` which were deprecated in 0.9.5
    - Replaced `dir_exe_only` and `dir_only` flags in `path_complete` with optional `path_filter`
      function that is used to filter paths out of completion results.
    - `perror()` no longer prepends "ERROR: " to the error message being printed

## 0.9.6 (2018-10-13)

- Bug Fixes
    - Fixed bug introduced in 0.9.5 caused by backing up and restoring `self.prompt` in
      `pseudo_raw_input`. As part of this fix, continuation prompts will not be redrawn with
      `async_update_prompt` or `async_alert`.
- Enhancements
    - All platforms now depend on [wcwidth](https://pypi.python.org/pypi/wcwidth) to assist with
      asynchronous alerts.
    - Macros now accept extra arguments when called. These will be tacked onto the resolved command.
    - All cmd2 commands run via `py` now go through `onecmd_plus_hooks`.

## 0.9.5 (2018-10-11)

- Bug Fixes
    - Fixed bug where `get_all_commands` could return non-callable attributes
    - Fixed bug where **alias** command was dropping quotes around arguments
    - Fixed bug where running help on argparse commands didn't work if they didn't support -h
    - Fixed transcript testing bug where last command in transcript has no expected output
    - Fixed bugs with how AutoCompleter and ArgparseFunctor handle argparse arguments with
      nargs=argparse.REMAINDER. Tab completion now correctly matches how argparse will parse the
      values. Command strings generated by ArgparseFunctor should now be compliant with how argparse
      expects REMAINDER arguments to be ordered.
    - Fixed bugs with how AutoCompleter handles flag prefixes. It is no longer hard-coded to use '-'
      and will check against the prefix_chars in the argparse object. Also, single-character tokens
      that happen to be a prefix char are not treated as flags by argparse and AutoCompleter now
      matches that behavior.
    - Fixed bug where AutoCompleter was not distinguishing between a negative number and a flag
    - Fixed bug where AutoCompleter did not handle -- the same way argparse does (all args after --
      are non-options)
- Enhancements
    - Added `exit_code` attribute of `cmd2.Cmd` class
        - Enables applications to return a non-zero exit code when exiting from `cmdloop`
    - `ACHelpFormatter` now inherits from `argparse.RawTextHelpFormatter` to make it easier for
      formatting help/description text
    - Aliases are now sorted alphabetically
    - The **set** command now tab completes settable parameter names
    - Added `async_alert`, `async_update_prompt`, and `set_window_title` functions
        - These allow you to provide feedback to the user in an asynchronous fashion, meaning alerts
          can display when the user is still entering text at the prompt. See
          [async_printing.py](https://github.com/python-cmd2/cmd2/blob/main/examples/async_printing.py)
          for an example.
    - Cross-platform colored output support
        - `colorama` gets initialized properly in `Cmd.__init()`
        - The `Cmd.colors` setting is no longer platform dependent and now has three values:
            - Terminal (default) - output methods do not strip any ANSI escape sequences when output
              is a terminal, but if the output is a pipe or a file the escape sequences are stripped
            - Always - output methods **never** strip ANSI escape sequences, regardless of the
              output destination
            - Never - output methods strip all ANSI escape sequences
    - Added `macro` command to create macros, which are similar to aliases, but can take arguments
      when called
    - All cmd2 command functions have been converted to use argparse.
    - Renamed argparse_example.py to decorator_example.py to help clarify its intent
- Deprecations
    - Deprecated the built-in `cmd2` support for colors including `Cmd.colorize()` and
      `Cmd._colorcodes`
- Deletions (potentially breaking changes)
    - The `preparse`, `postparsing_precmd`, and `postparsing_postcmd` methods _deprecated_ in the
      previous release have been deleted \* The new application lifecycle hook system allows for
      registration of callbacks to be called at various points in the lifecycle and is more powerful
      and flexible than the previous system
    - `alias` is now a command with subcommands to create, list, and delete aliases. Therefore its
      syntax has changed. All current alias commands in startup scripts or transcripts will break
      with this release.
    - `unalias` was deleted since `alias delete` replaced it

## 0.9.4 (2018-08-21)

- Bug Fixes
    - Fixed bug where `preparse` was not getting called
    - Fixed bug in parsing of multiline commands where matching quote is on another line
- Enhancements
    - Improved implementation of lifecycle hooks to support a plugin framework, see `docs/hooks.rst`
      for details.
    - New dependency on `attrs` third party module
    - Added `matches_sorted` member to support custom sorting of tab completion matches
    - Added
      [tab_autocomp_dynamic.py](https://github.com/python-cmd2/cmd2/blob/main/examples/tab_autocomp_dynamic.py)
      example
        - Demonstrates updating the argparse object during init instead of during class construction
- Deprecations
    - Deprecated the following hook methods, see `hooks.rst` for full details:
        - `cmd2.Cmd.preparse()` - equivalent functionality available via
          `cmd2.Cmd.register_postparsing_hook()`
        - `cmd2.Cmd.postparsing_precmd()` - equivalent functionality available via
          `cmd2.Cmd.register_postparsing_hook()`
        - `cmd2.Cmd.postparsing_postcmd()` - equivalent functionality available via
          `cmd2.Cmd.register_postcmd_hook()`

## 0.8.9 (2018-08-20)

- Bug Fixes
    - Fixed extra slash that could print when tab completing users on Windows

## 0.9.3 (2018-07-12)

- Bug Fixes
    - Fixed bug when StatementParser `__init__()` was called with `terminators` equal to `None`
    - Fixed bug when `Cmd.onecmd()` was called with a raw `str`
- Enhancements
    - Added `--clear` flag to `history` command that clears both the command and readline history.
- Deletions
    - The `CmdResult` helper class which was _deprecated_ in the previous release has now been
      deleted
        - It has been replaced by the improved `CommandResult` class

## 0.9.2 (2018-06-28)

- Bug Fixes
    - Fixed issue where piping and redirecting did not work correctly with paths that had spaces
- Enhancements
    - Added ability to print a header above tab completion suggestions using `completion_header`
      member
    - Added `pager` and `pager_chop` attributes to the `cmd2.Cmd` class
        - `pager` defaults to **less -RXF** on POSIX and **more** on Windows
        - `pager_chop` defaults to **less -SRXF** on POSIX and **more** on Windows
    - Added `chop` argument to `cmd2.Cmd.ppaged()` method for displaying output using a pager
        - If `chop` is `False`, then `self.pager` is used as the pager
        - Otherwise `self.pager_chop` is used as the pager
    - Greatly improved the
      [table_display.py](https://github.com/python-cmd2/cmd2/blob/main/examples/table_display.py)
      example
        - Now uses the new [tableformatter](https://github.com/python-tableformatter/tableformatter)
          module which looks better than `tabulate`
- Deprecations
    - The `CmdResult` helper class is _deprecated_ and replaced by the improved `CommandResult`
      class
        - `CommandResult` has the following attributes: **stdout**, **stderr**, and **data**
            - `CmdResult` had attributes of: **out**, **err**, **war**
        - `CmdResult` will be deleted in the next release

## 0.8.8 (2018-06-28)

- Bug Fixes
    - Prevent crashes that could occur attempting to open a file in non-existent directory or with
      very long filename
- Enhancements
    - `display_matches` is no longer restricted to delimited strings

## 0.9.1 (2018-05-28)

- Bug Fixes
    - fix packaging error for 0.8.x versions (yes we had to deploy a new version of the 0.9.x series
      to fix a packaging error with the 0.8.x version)

## 0.9.0 (2018-05-28)

- Bug Fixes
    - If self.default_to_shell is true, then redirection and piping are now properly passed to the
      shell. Previously it was truncated.
    - Submenus now call all hooks, it used to just call precmd and postcmd.
- Enhancements
    - Automatic completion of `argparse` arguments via `cmd2.argparse_completer.AutoCompleter`
        - See the
          [tab_autocompletion.py](https://github.com/python-cmd2/cmd2/blob/main/examples/tab_autocompletion.py)
          example for a demonstration of how to use this feature
    - `cmd2` no longer depends on the `six` module
    - `cmd2` is now a multi-file Python package instead of a single-file module
    - New pyscript approach that provides a pythonic interface to commands in the cmd2 application.
    - Switch command parsing from pyparsing to custom code which utilizes shlex.
        - The object passed to do*\* methods has changed. It no longer is the pyparsing object, it's
          a new Statement object, which is a subclass of `str`. The statement object has many
          attributes which give you access to various components of the parsed input. If you were
          using anything but the string in your do*\* methods, this change will require you to
          update your code.
        - `commentGrammars` is no longer supported or available. Comments are C-style or python
          style.
        - Input redirection no longer supported. Use the load command instead.
        - `multilineCommand` attribute is `now multiline_command`
        - `identchars` is now ignored. The standardlibrary cmd uses those characters to split the
          first "word" of the input, but cmd2 hasn't used those for a while, and the new parsing
          logic parses on whitespace, which has the added benefit of full unicode support, unlike
          cmd or prior versions of cmd2.
        - `set_posix_shlex` function and `POSIX_SHLEX` variable have been removed. Parsing behavior
          is now always the more forgiving `posix=false`.
        - `set_strip_quotes` function and `STRIP_QUOTES_FOR_NON_POSIX` have been removed. Quotes are
          stripped from arguments when presented as a list (a la `sys.argv`), and present when
          arguments are presented as a string ( like the string passed to do\_\*).
- Changes
    - `strip_ansi()` and `strip_quotes()` functions have moved to new utils module
    - Several constants moved to new constants module
    - Submenu support has been moved to a new
      [cmd2-submenu](https://github.com/python-cmd2/cmd2-submenu) plugin. If you use submenus, you
      will need to update your dependencies and modify your imports.
- Deletions (potentially breaking changes)
    - Deleted all `optparse` code which had previously been deprecated in release 0.8.0
        - The `options` decorator no longer exists
        - All `cmd2` code should be ported to use the new `argparse`-based decorators
        - See the
          [Argument Processing](http://cmd2.readthedocs.io/en/latest/argument_processing.html)
          section of the documentation for more information on these decorators
        - Alternatively, see the
          [argparse_example.py](https://github.com/python-cmd2/cmd2/blob/main/examples/argparse_example.py)
    - Deleted `cmd_with_subs_completer`, `get_subcommands`, and `get_subcommand_completer`
        - Replaced by default AutoCompleter implementation for all commands using argparse
    - Deleted support for old method of calling application commands with `cmd()` and `self`
    - `cmd2.redirector` is no longer supported. Output redirection can only be done with '>' or '>>'
    - Deleted `postparse()` hook since it was redundant with `postparsing_precmd`
- Python 2 no longer supported
    - `cmd2` now supports Python 3.4+
- Known Issues
    - Some developers have noted very slow performance when importing the `cmd2` module. The issue
      it intermittent, and investigation of the root cause is ongoing.

## 0.8.6 (2018-05-27)

- Bug Fixes
    - Commands using the @with_argparser_and_unknown_args were not correctly recognized when tab
      completing
    - Fixed issue where completion display function was overwritten when a submenu quits
    - Fixed `AttributeError` on Windows when running a `select` command cause by **pyreadline** not
      implementing `remove_history_item`
- Enhancements
    - Added warning about **libedit** variant of **readline** not being supported on macOS
    - Added tab completion of alias names in value field of **alias** command
    - Enhanced the `py` console in the following ways
        - Added tab completion of Python identifiers instead of **cmd2** commands
        - Separated the `py` console history from the **cmd2** history

## 0.8.5 (2018-04-15)

- Bug Fixes
    - Fixed a bug with all argument decorators where the wrapped function wasn't returning a value
      and thus couldn't cause the cmd2 app to quit

- Enhancements
    - Added support for verbose help with -v where it lists a brief summary of what each command
      does
    - Added support for categorizing commands into groups within the help menu
        - See the
          [Grouping Commands](http://cmd2.readthedocs.io/en/latest/argument_processing.html?highlight=verbose#grouping-commands)
          section of the docs for more info
        - See
          [help_categories.py](https://github.com/python-cmd2/cmd2/blob/main/examples/help_categories.py)
          for an example
    - Tab completion of paths now supports ~user user path expansion
    - Simplified implementation of various tab completion functions so they no longer require
      `ctypes`
    - Expanded documentation of `display_matches` list to clarify its purpose. See cmd2.py for this
      documentation.
    - Adding opening quote to tab completion if any of the completion suggestions have a space.

- **Python 2 EOL notice**
    - This is the last release where new features will be added to `cmd2` for Python 2.7
    - The 0.9.0 release of `cmd2` will support Python 3.4+ only
    - Additional 0.8.x releases may be created to supply bug fixes for Python 2.7 up until August
      31, 2018
    - After 2018-08-31 not even bug fixes will be provided for Python 2.7

## 0.8.4 (2018-04-10)

- Bug Fixes
    - Fixed conditional dependency issue in setup.py that was in 0.8.3.

## 0.8.3 (2018-04-09)

- Bug Fixes
    - Fixed `help` command not calling functions for help topics
    - Fixed not being able to use quoted paths when redirecting with `<` and `>`

- Enhancements
    - Tab completion has been overhauled and now supports completion of strings with quotes and
      spaces.
    - Tab completion will automatically add an opening quote if a string with a space is completed.
    - Added `delimiter_complete` function for tab completing delimited strings
    - Added more control over tab completion behavior including the following flags. The use of
      these flags is documented in cmd2.py
        - `allow_appended_space`
        - `allow_closing_quote`
    - Due to the tab completion changes, non-Windows platforms now depend on
      [wcwidth](https://pypi.python.org/pypi/wcwidth).
    - An alias name can now match a command name.
    - An alias can now resolve to another alias.

- Attribute Changes (Breaks backward compatibility)
    - `exclude_from_help` is now called `hidden_commands` since these commands are hidden from
      things other than help, including tab completion
        - This list also no longer takes the function names of commands (`do_history`), but instead
          uses the command names themselves (`history`)
    - `excludeFromHistory` is now called `exclude_from_history`
    - `cmd_with_subs_completer()` no longer takes an argument called `base`. Adding tab completion
      to subcommands has been simplified to declaring it in the subcommand parser's default
      settings. This easily allows arbitrary completers like path_complete to be used. See
      [subcommands.py](https://github.com/python-cmd2/cmd2/blob/main/examples/subcommands.py) for an
      example of how to use tab completion in subcommands. In addition, the docstring for
      `cmd_with_subs_completer()` offers more details.

## 0.8.2 (2018-03-21)

- Bug Fixes
    - Fixed a bug in tab completion of command names within sub-menus
    - Fixed a bug when using persistent readline history in Python 2.7
    - Fixed a bug where the `AddSubmenu` decorator didn't work with a default value for
      `shared_attributes`
    - Added a check to `ppaged()` to only use a pager when running in a real fully functional
      terminal
- Enhancements
    - Added
      [quit_on_sigint](http://cmd2.readthedocs.io/en/latest/settingchanges.html#quit-on-sigint)
      attribute to enable canceling current line instead of quitting when Ctrl+C is typed
    - Added possibility of having readline history preservation in a SubMenu
    - Added
      [table_display.py](https://github.com/python-cmd2/cmd2/blob/main/examples/table_display.py)
      example to demonstrate how to display tabular data
    - Added command aliasing with `alias` and `unalias` commands
    - Added the ability to load an initialization script at startup
        - See
          [alias_startup.py](https://github.com/python-cmd2/cmd2/blob/main/examples/alias_startup.py)
          for an example
    - Added a default SIGINT handler which terminates any open pipe subprocesses and re-raises a
      KeyboardInterrupt
    - For macOS, will load the `gnureadline` module if available and `readline` if not

## 0.8.1 (2018-03-09)

- Bug Fixes
    - Fixed a bug if a non-existent **do\_\*** method was added to the `exclude_from_help` list
    - Fixed a bug in a unit test which would fail if your home directory was empty on a Linux system
    - Fixed outdated help text for the **edit** command
    - Fixed outdated
      [remove_unused.py](https://github.com/python-cmd2/cmd2/blob/main/examples/remove_unused.py)
- Enhancements
    - Added support for sub-menus.
        - See [submenus.py](https://github.com/python-cmd2/cmd2/blob/main/examples/submenus.py) for
          an example of how to use it
    - Added option for persistent readline history
        - See
          [persistent_history.py](https://github.com/python-cmd2/cmd2/blob/main/examples/persistent_history.py)
          for an example
        - See the
          [Searchable command history](http://cmd2.readthedocs.io/en/latest/freefeatures.html#searchable-command-history)
          section of the documentation for more info
    - Improved PyPI packaging by including unit tests and examples in the tarball
    - Improved documentation to make it more obvious that **poutput()** should be used instead of
      **print()**
    - `exclude_from_help` and `excludeFromHistory` are now instance instead of class attributes
    - Added flag and index based tab completion helper functions
        - See
          [tab_completion.py](https://github.com/python-cmd2/cmd2/blob/main/examples/tab_completion.py)
    - Added support for displaying output which won't fit on the screen via a pager using `ppaged()`
        - See
          [paged_output.py](https://github.com/python-cmd2/cmd2/blob/main/examples/paged_output.py)
- Attributes Removed (**can cause breaking changes**)
    - `abbrev` - Removed support for abbreviated commands
        - Good tab completion makes this unnecessary and its presence could cause harmful unintended
          actions
    - `case_insensitive` - Removed support for case-insensitive command parsing
        - Its presence wasn't very helpful and could cause harmful unintended actions

## 0.8.0 (2018-02-01)

- Bug Fixes
    - Fixed unit tests on Python 3.7 due to changes in how re.escape() behaves in Python 3.7
    - Fixed a bug where unknown commands were getting saved in the history
- Enhancements
    - Three new decorators for **do\_\*** commands to make argument parsing easier
        - **with_argument_list** decorator to change argument type from str to List[str]
            - **do\_\*** commands get a single argument which is a list of strings, as pre-parsed by
              shlex.split()
        - **with_argparser** decorator for strict argparse-based argument parsing of command
          arguments
            - **do\_\*** commands get a single argument which is the output of argparse.parse_args()
        - **with_argparser_and_unknown_args** decorator for argparse-based argument parsing, but
          allows unknown args
            - **do\_\*** commands get two arguments, the output of argparse.parse_known_args()
    - See the [Argument Processing](http://cmd2.readthedocs.io/en/latest/argument_processing.html)
      section of the documentation for more information on these decorators
        - Alternatively, see the
          [argparse_example.py](https://github.com/python-cmd2/cmd2/blob/main/examples/argparse_example.py)
          and [arg_print.py](https://github.com/python-cmd2/cmd2/blob/main/examples/arg_print.py)
          examples
    - Added support for Argparse subcommands when using the **with_argument_parser** or \*
      \*with_argparser_and_unknown_args\*\* decorators
        - See
          [subcommands.py](https://github.com/python-cmd2/cmd2/blob/main/examples/subcommands.py)
          for an example of how to use subcommands
        - Tab completion of subcommand names is automatically supported
    - The **\_\_relative_load** command is now hidden from the help menu by default
        - This command is not intended to be called from the command line, only from within scripts
    - The **set** command now has an additional **-a/--all** option to also display read-only
      settings
    - The **history** command can now run, edit, and save prior commands, in addition to displaying
      prior commands.
    - The **history** command can now automatically generate a transcript file for regression
      testing
        - This makes creating regression tests for your `cmd2` application trivial
- Commands Removed
    - The **cmdenvironment** has been removed and its functionality incorporated into the
      **-a/--all** argument to **set **
    - The **show** command has been removed. Its functionality has always existing within **set**
      and continues to do so
    - The **save** command has been removed. The capability to save commands is now part of the
      **history** command.
    - The **run** command has been removed. The capability to run prior commands is now part of the
      **history** command.
- Other changes
    - The **edit** command no longer allows you to edit prior commands. The capability to edit prior
      commands is now part of the **history** command. The **edit** command still allows you to edit
      arbitrary files.
    - the **autorun_on_edit** setting has been removed.
    - For Python 3.4 and earlier, `cmd2` now has an additional dependency on the `contextlib2`
      module
- Deprecations
    - The old **options** decorator for optparse-based argument parsing is now _deprecated_
        - The old decorator is still present for now, but will be removed in a future release
        - `cmd2` no longer includes **optparse.make_option**, so if your app needs it import
          directly from optparse

## 0.7.9 (2018-01-04)

- Bug Fixes
    - Fixed a couple broken examples
- Enhancements
    - Improved documentation for modifying shortcuts (command aliases)
    - Made `pyreadline` a dependency on Windows to ensure tab completion works
- Other changes
    - Abandoned official support for Python 3.3. It should still work, just don't have an easy way
      to test it anymore.

## 0.7.8 (2017-11-08)

- Bug Fixes
    - Fixed `poutput()` so it can print an integer zero and other **falsy** things
    - Fixed a bug which was causing autodoc to fail for building docs on Readthedocs
    - Fixed bug due to `pyperclip` dependency radically changing its project structure in latest
      version
- Enhancements
    - Improved documentation for user-settable environment parameters
    - Improved documentation for overriding the default supported comment styles
    - Added `runcmds_plus_hooks()` method to run multiple commands w/o a cmdloop

## 0.7.7 (2017-08-25)

- Bug Fixes
    - Added workaround for bug which occurs in Python 2.7 on Linux when `pygtk` is installed
    - `pfeedback()` now honors feedback_to_output setting and won't redirect when it is `False`
    - For `edit` command, both **editor** and **filename** can now have spaces in the name/path
    - Fixed a bug which occurred when stdin was a pipe instead of a tty due to input redirection
- Enhancements
    - `feedback_to_output` now defaults to `False` so info like command timing won't redirect
    - Transcript regular expressions now have predictable, tested, and documented behavior
        - This makes a breaking change to the format and expectations of transcript testing
        - The prior behavior removed whitespace before making the comparison, now whitespace must
          match exactly
        - Prior version did not allow regexes with whitespace, new version allows any regex
    - Improved display for `load` command and input redirection when **echo** is `True`

## 0.7.6 (2017-08-11)

- Bug Fixes
    - Case-sensitive command parsing was completely broken and has been fixed
    - `<Ctrl>+d` now properly quits when case-sensitive command parsing is enabled
    - Fixed some pyperclip clipboard interaction bugs on Linux
    - Fixed some timing bugs when running unit tests in parallel by using monkeypatch
- Enhancements
    - Enhanced tab completion of cmd2 command names to support case-insensitive completion
    - Added an example showing how to remove unused commands
    - Improved how transcript testing handles prompts with ANSI escape codes by stripping them
    - Greatly improved implementation for how command output gets piped to a shell command

## 0.7.5 (2017-07-08)

- Bug Fixes
    - `case_insensitive` is no longer a runtime-settable parameter, but it was still listed as such
    - Fixed a recursive loop bug when abbreviated commands are enabled and it could get stuck in the
      editor forever
        - Added additional command abbreviations to the "exclude from history" list
    - Fixed argparse_example.py and pirate.py examples and transcript_regex.txt transcript
    - Fixed a bug in a unit test which occurred under unusual circumstances
- Enhancements
    - Organized all attributes used to configure the ParserManager into a single location
    - Set the default value of `abbrev` to `False` (which controls whether or not abbreviated
      commands are allowed)
        - With good tab completion of command names, using abbreviated commands isn't particularly
          useful
        - And it can create complications if you are't careful
    - Improved implementation of `load` to use command queue instead of nested inner loop

## 0.7.4 (2017-07-03)

- Bug fixes
    - Fixed a couple bugs in interacting with pastebuffer/clipboard on macOS and Linux
    - Fixed a couple bugs in edit and save commands if called when history is empty
    - Ability to pipe `cmd2` command output to a shell command is now more reliable, particularly on
      Windows
    - Fixed a bug in `pyscript` command on Windows related to `\` being interpreted as an escape
- Enhancements
    - Ensure that path and shell command tab completion results are alphabetically sorted
    - Removed feature for load command to load scripts from URLS
        - It didn't work, there were no unit tests, and it felt out of place
    - Removed presence of a default file name and default file extension
        - These also strongly felt out of place
        - `load` and `_relative_load` now require a file path
        - `edit` and `save` now use a temporary file if a file path isn't provided
    - `load` command has better error checking and reporting
    - Clipboard copy and paste functionality is now handled by the **pyperclip** module
    - `shell` command now supports redirection and piping of output
    - Added a lot of unit tests
- Other changes
    - Removed pause command
    - Added a dependency on the **pyperclip** module

## 0.7.3 (2017-06-23)

- Bug fixes
    - Fixed a bug in displaying a span of history items when only an end index is supplied
    - Fixed a bug which caused transcript test failures to display twice
- Enhancements
    - Added the ability to exclude commands from the help menu (**eof** included by default)
    - Redundant **list** command removed and features merged into **history** command
    - Added **pyscript** command which supports tab completion and running Python scripts with
      arguments
    - Improved tab completion of file system paths, command names, and shell commands
        - Thanks to Kevin Van Brunt for all of the help with debugging and testing this
    - Changed default value of USE_ARG_LIST to True - this affects the beavhior of all **@options**
      commands
        - **WARNING**: This breaks backwards compatibility, to restore backwards compatibility, add
          this to the \*\* \*\*init\*\*()\*\* method in your custom class derived from cmd2.Cmd:
            - cmd2.set_use_arg_list(False)
        - This change improves argument parsing for all new applications
    - Refactored code to encapsulate most of the pyparsing logic into a ParserManager class

## 0.7.2 (2017-05-22)

- Added a MANIFEST.ini file to make sure a few extra files get included in the PyPI source
  distribution

## 0.7.1 (2017-05-22)

- Bug fixes
    - `-` wasn't being treated as a legal character
    - The allow_cli_args attribute wasn't properly disabling parsing of args at invocation when
      False
    - py command wasn't allowing scripts which used _cmd_ function prior to entering an interactive
      Python session
    - Don't throw exception when piping output to a shell command
    - Transcript testing now properly calls `preloop` before and `postloop` after
    - Fixed readline bug related to ANSI color escape codes in the prompt
- Added CONTRIBUTING.md and CODE_OF_CONDUCT.md files
- Added unicode parsing unit tests and listed unicode support as a feature when using Python 3
- Added more examples and improved documentation
    - Example for how use cmd2 in a way where it doesn't own the main loop so it can integrate with
      external event loops
    - Example for how to use argparse for parsing command-line args at invocation
    - Example for how to use the **py** command to run Python scripts which use conditional control
      flow
    - Example of how to use regular expressions in a transcript test
- Added CmdResult namedtumple for returning and storing results
- Added local file system path completion for `edit`, `load`, `save`, and `shell` commands
- Add shell command completion for `shell` command or `!` shortcut
- Abbreviated multiline commands are no longer allowed (they never worked correctly anyways)

## 0.7.0 (2017-02-23)

- Refactored to use six module for a unified codebase which supports both Python 2 and Python 3
- Stabilized on all platforms (Windows, Mac, Linux) and all supported Python versions (2.7, 3.3,
  3.4, 3.5, 3.6, PyPy)
- Added lots of unit tests and fixed a number of bugs
- Improved documentation and moved it to cmd2.readthedocs.io

## 0.6.9 (2016-10-03)

- Support Python 3 input()
- Fix subprocess.mswindows bug
- Add Python3.6 support
- Drop distutils from setup.py

## 0.6.8 (2014-12-09)

- better editor checking (by Ian Cordascu)

## 0.6.6.1 (2013-08-14)

- No changes to code trunk. Generated sdist from Python 2.7 to avoid 2to3 changes being applied to
  source. ( Issue https://bitbucket.org/catherinedevlin/cmd2/issue/6/packaging-bug)

## 0.6.6 (2013-08-06)

- Added fix by bitbucket.org/desaintmartin to silence the editor check.
  bitbucket.org/catherinedevlin/cmd2/issue/1/silent-editor-check

## 0.6.5.1 (2013-03-18)

- Bugfix for setup.py version check for Python 2.6, contributed by Tomaz Muraus
  (https://bitbucket.org/kami)

## 0.6.5 (2013-02-28)

- Belatedly began a NEWS.txt
- Changed pyparsing requirement for compatibility with Python version (2 vs 3)
