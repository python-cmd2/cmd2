# Integrating with the OS

## How to redirect output

See [Output Redirection and Pipes](./redirection.md#output-redirection-and-pipes)

## Executing OS commands from within `cmd2`

`cmd2` includes a `shell` command which executes its arguments in the operating system shell:

    (Cmd) shell ls -al

If you use the default [Shortcuts](./shortcuts_aliases_macros.md#shortcuts) defined in `cmd2` you'll
get a `!` shortcut for `shell`, which allows you to type:

    (Cmd) !ls -al

!!! note

    `cmd2` provides user-friendly tab completion throughout the process of running a shell command -
    first for the shell command name itself, and then for file paths in the argument section.

    However, a `cmd2` application effectively **becomes** the shell, so if you have _extra_ shell
    completion configured for your particular shell such as `bash`, `zsh`, `fish`, etc. then this
    will not be available within `cmd2`.

## Editors

`cmd2` includes the built-in `edit` command which runs a text editor and optionally opens a file
with it:

    (Cmd) edit foo.txt

The editor used is determined by the `editor` settable parameter and can be either a text editor
such as **vim** or a graphical editor such as **VSCode**. To set it:

    set editor <program_name>

If you have the `EDITOR` environment variable set, then this will be the default value for `editor`.
If not, then `cmd2` will attempt to search for any in a list of common editors for your operating
system.

## Terminal pagers

Output of any command can be displayed one page at a time using the [cmd2.Cmd.ppaged][] method. A
pager is only used when the terminal is interactive. Inside a script, or when the command's output
is redirected or piped, `ppaged()` falls back to `poutput()`.

### Built-in pager

Where `self.use_builtin_pager` is `True`, `ppaged()` displays its output in a built-in pager rather
than handing the terminal to an external program. That is the default in two cases:

- **The application enables the [bottom toolbar](./prompt.md#bottom-toolbar).** The toolbar stays
  visible and keeps refreshing beneath the paged output, and `cmd2` never gives up control of the
  terminal.
- **On Windows.** Its own pager, `more`, always wraps, and can lose text which is not ASCII.

Everywhere else it is `False`, and `ppaged()` uses an [external pager](#external-pagers). An
application can set it to `True` to use the built-in pager on any platform, with or without a
toolbar.

When the output fits on the screen, `ppaged()` prints it directly, above the toolbar if there is
one. Where the command toolbar is not running, short output needs no display of its own. `ppaged()`
leaves the toolbar as many rows as it took when it was last drawn, or one row before it has been
drawn. A final newline moves the cursor to the next row. The first line may continue a line which
earlier output left unfinished, so unless it is empty, it is given a row more to wrap onto. So on a
24-row terminal without a toolbar, 22 rows of text fit and 23 open the pager. Text which ends
without a newline, or begins with one, can use a row more.

The following calls print `firstsecond` on one line when the text fits.

```py
self.ppaged("first", end="")
self.poutput("second")
```

The built-in pager takes over the whole screen while it is open, and the terminal shows what it
showed before once the pager is closed, down to a line which earlier output left unfinished and
later output continues. So none of the paged output is left on the screen or in the terminal's
scrollback to read or copy afterwards. The default external pager on POSIX systems, `less -RXF`,
leaves the last page it showed. Applications whose users rely on that can set
`self.use_builtin_pager = False`, as [External pagers](#external-pagers) describes.

Where the toolbar has [reserved rows](./prompt.md#enabling-the-toolbar), a line which earlier output
left unfinished is ended before the pager opens, and later output starts on a new line.

| Keys                               | Action                                            |
| ---------------------------------- | ------------------------------------------------- |
| `Space`, `PageDown`, `f`, `Ctrl-F` | Forward one page                                  |
| `b`, `PageUp`, `Ctrl-B`            | Back one page                                     |
| `d` / `u`, `Ctrl-D` / `Ctrl-U`     | Forward / back half a page                        |
| `j` / `k`, `Down` / `Up`, `Enter`  | Down / up one line                                |
| `h` / `l`, `Left` / `Right`        | Scroll left / right (chopped output only)         |
| `g` / `G`, `Home` / `End`          | Jump to the beginning / end                       |
| `/` / `?`                          | Search forward / backward                         |
| `n` / `N`                          | Jump to the next / previous match                 |
| `q`, `Escape`, `Ctrl-C`            | Close the pager and return to the running command |
| `Ctrl-Z`                           | Suspend to the background, where supported        |

Any other key is ignored. None of them edits or selects the output, and none is kept for the next
prompt.

Every match of a search is marked, and the one which was last gone to is marked apart from the
others, since the built-in pager shows no cursor. Its style is `Cmd2Style.PAGER_SEARCH_CURRENT`,
which a [theme](./theme.md#customizing-the-built-in-pager) can change. A match is in one line, so
only the first line of text pasted into a search is searched for.

The keys which scroll count rows of the screen, and a wrapped line takes more than one. `Down` moves
the text up by one row, whether that row is a line of its own or one row of a wrapped line, and a
page moves it by a screen less one row. A line taller than the screen is shown by itself while any
row of it is at the top, so scrolling past its end brings the next line to the top all at once.
Scrolling stops with the last row of the output at the bottom of the screen, which is also what `G`
shows.

Passing `chop=True` truncates lines longer than the screen width instead of wrapping them, and the
hidden columns remain reachable with the left and right arrow keys. Unlike the default external
pager on Windows (`more`), the built-in pager supports chopping on every platform.

A truncated line has a `>` in the last column for as long as more of it is to the right, as in
`less`:

```
Name        Department        Start date     Locat>
Alice       Engineering       2021-03-15     Build>
Bob         Sales
```

A line which just fits has no mark. Spaces at the end of a line count as more of it, so a line
padded with them can have the mark with nothing to read to the right. The character under the mark
is shown once the output is scrolled. A search scrolls far enough to show its match beside the mark
and not under it, and a click on the mark does nothing. The style of the mark is
`Cmd2Style.PAGER_LINE_CONTINUES`, which a [theme](./theme.md#customizing-the-built-in-pager) can
change.

Rich styles in the paged output are preserved: colors are rendered while scrolling and searching,
and the visible text of a hyperlink is shown without its escape sequence metadata.

A character which the terminal's encoding cannot represent is shown as a backslash escape, such as
`\u6f22`, as it is in output which is printed without paging.

The built-in pager keeps the last column of each row free, as a place for its cursor at the end of a
line. So `ppaged()` renders for one column less than the pager's window has, and a table or rule
which Rich makes as wide as the terminal is a column or two narrower there than `poutput()` prints
it. That holds for short output which is printed without paging too. Only a line too long for the
row uses that column, for its text or for the `>`.

#### Known limits

These come from the pager itself, or from `prompt-toolkit`, which it is built on:

- **A search looks for plain text only.** It has no regular expressions, and upper and lower case
  are different.
- **`Escape` takes about half a second to close the pager.** `prompt-toolkit` waits to see whether
  it begins a longer sequence, such as the one an arrow key sends. `q` and `Ctrl-C` close the pager
  at once.
- **The first jump to the far end of a very long line can be slow.** Everything before the place
  jumped to has to be read once. With a screen full of lines of 500,000 characters each, that takes
  about a tenth of a second for most text, and up to 0.7 seconds in the worst case measured.
  Scrolling from there is fast.
- **Emoji made of several characters can be misplaced.** Examples are a red heart (❤️), a flag, and
  an emoji with a skin tone or for a family. Terminals differ in how many columns they draw one on,
  and `prompt-toolkit` adds up the columns of its characters. Where the two disagree, the rest of
  the row is shifted, and scrolling can leave stray characters in it. Such an emoji can also be cut
  in two at the right edge. An emoji which is a single character, such as 😀, is not affected.

These are faults of particular terminals, which the pager cannot avoid:

- **iTerm2** can leave a gap one character wide near the right edge after scrolling past characters
  two columns wide, such as Chinese characters and emoji. It is mostly seen in wrapped output, since
  the `>` on a truncated line takes the last column.
- **tmux** puts an accent or another combining mark which is in the last column on the character
  before it. So accented letters and Thai text can be wrong at the right edge, other than on a
  truncated line with a `>` there.
- **The classic Windows console** (`conhost.exe`) gives a combining mark a column of its own. So
  accented letters written with combining marks and Thai text are misaligned at the right edge, and
  scrolling leaves stray characters. It also loses an emoji which is pasted into a search, as it
  does at any prompt. Typing one works. Windows Terminal has neither problem.
- **A legacy Windows console**, which is one that
  [cannot process escape sequences](./prompt.md#refreshing-the-toolbar), closes the pager at the
  first `Escape` of a quick double `Escape`. The second one reaches the next prompt, where it can
  spoil the first key typed within about a second.

Applications whose users are affected can use an [external pager](#external-pagers) instead.

### External pagers

Set `self.use_builtin_pager = False` to always use the external commands configured in `self.pager`
and `self.pager_chop`. This is the opt-out for applications which need `less` features the built-in
pager does not provide. External pagers temporarily hide the toolbar and restore it on exit.

The built-in pager shares the command toolbar's display. When the command toolbar is absent, the
pager opens its own display as needed and shows the toolbar if enabled. Even with
`self.use_builtin_pager = True`, `ppaged()` uses the external pager in the following cases.

- **A prompt is waiting for input.** This applies when another thread calls `ppaged()` during the
  main prompt, `read_input()`, `read_secret()`, or `select()`.
- **The application has suspended the toolbar.** [cmd2.Cmd.suspend_bottom_toolbar][] also prevents
  the built-in pager from opening its own display, even without a toolbar.
- **Rows are reserved for the toolbar, and the command toolbar is not running.** This can happen
  when another thread calls `ppaged()` between two commands.
- **The terminal uses a [plain prompt](./prompt.md#commands-that-take-over-the-terminal).** This
  includes terminals where `prompt-toolkit` treats `TERM=dumb` or `TERM=unknown` as a signal to
  avoid cursor movement.
- **The display cannot start.** If the command toolbar fails to start, `ppaged()` leaves it
  disabled. If the pager cannot measure its own display or start it, `cmd2` reports the error once
  and skips that display for the rest of the session.
- **The toolbar fails after startup.** If `get_bottom_toolbar()` raises an exception while the
  built-in pager is open, the pager closes and `ppaged()` sends the same output to the external
  pager. Later calls to `ppaged()` in that command also use the external pager. This applies even
  when `onecmd_plus_hooks()` runs the command outside the command loop. The next command can use the
  built-in pager again.

The external pager is the command in `self.pager`, or `self.pager_chop` when chopping long lines:
`less` on POSIX systems and `more` on Windows by default. If that program cannot be run, for example
because it is not installed, the output is printed without paging. A pager command which could not
be run is not tried again while the application is running. `self.pager` and `self.pager_chop` are
separate commands, so the shell may report each of them once. The built-in pager runs no program, so
none of this affects it.

Alternatively, a terminal pager can be invoked directly using the ability to run shell commands with
the `!` shortcut like so:

    (Cmd) !less foo.txt

!!! warning

    Once you are in an external terminal pager, that program temporarily has control of your
    terminal, **NOT** `cmd2`. Typically you can use either the arrow keys or `<PageUp>`/`<PageDown>`
    keys to scroll around or type `q` to quit the pager and return control to your `cmd2`
    application.

## Exit codes

The `self.exit_code` attribute of your `cmd2` application controls what exit code is returned from
`cmdloop()` when it completes. It is your job to make sure that this exit code gets sent to the
shell when your application exits by calling `sys.exit(app.cmdloop())`.

## Invoking With Arguments

Typically you would invoke a `cmd2` program by typing:

    $ python mycmd2program.py

or:

    $ mycmd2program.py

Either of these methods will launch your program and enter the `cmd2` command loop, which allows the
user to enter commands, which are then executed by your program.

You may want to execute commands in your program without prompting the user for any input. There are
several ways you might accomplish this task. One is to pipe commands and their arguments into your
program via standard input. You don't need to do anything to your program in order to use this
technique. Here's a demonstration using the `examples/cmd_as_argument.py` included in the source
code of `cmd2`:

    $ echo "speak -p some words" | uv run examples/cmd_as_argument.py
    omesay ordsway

Using this same approach you could create a text file containing the commands you would like to run,
one command per line in the file. Say your file was called `somecmds.txt`. To run the commands in
the text file using your `cmd2` program (from a Windows command prompt):

    c:\cmd2> type somecmds.txt | uv run examples/cmd_as_argument.py
    omesay ordsway

By default, `cmd2` programs also look for commands passed as arguments from the operating system
shell, and execute those commands before entering the command loop:

    $ uv run examples/cmd_as_argument.py help

    Documented Commands
    ───────────────────
    alias  help     macro   orate  run_pyscript  say  shell      speak
    edit   history  mumble  quit   run_script    set  shortcuts

    (Cmd)

You may need more control over command line arguments passed from the operating system shell. For
example, you might have a command inside your `cmd2` program which itself accepts arguments, and
maybe even option strings. Say you wanted to run the `speak` command from the operating system
shell, but have it say it in pig latin - just group the command and its arguments inside either
double or single quotes:

    $ uv run examples/cmd_as_argument.py "speak -p hello there"
    ellohay heretay
    (Cmd)

If you want to start your application using a custom `argparse` parser to collect high-level
application arguments but still want to be able to pass extra unknown arguments as commands at
invocation, then see the
[argparse_example.py](https://github.com/python-cmd2/cmd2/blob/main/examples/argparse_example.py)
example. Using this methodology you can call it like so:

    $ uv run examples/argparse_example.py -c blue help

Check the source code of this example, especially the `if __name__ == "__main__":` block, to see the
technique.

### Automating cmd2 apps from other CLI/CLU tools

While `cmd2` is designed to create **interactive** command-line applications which enter a
Read-Evaluate-Print-Loop (REPL), there are a great many times when it would be useful to use a
`cmd2` application as a run-and-done command-line utility for purposes of automation and scripting.

This is easily achieved by combining the following capabilities of `cmd2`:

1.  Ability to invoke a `cmd2` application with arguments
2.  Ability to set an exit code when leaving a `cmd2` application
3.  Ability to exit a `cmd2` application with the `quit` command

Here is a simple example which doesn't require the quit command since the custom `exit` command
quits while returning an exit code:

    $ uv run examples/exit_code.py "exit 23"
    'examples/exit_code.py' exiting with code: 23
    $ echo $?
    23

Here is another example using `quit`:

    $ uv run examples/cmd_as_argument.py "speak -p hello there" quit
    ellohay heretay
    $
