# Prompt

`cmd2` issues a configurable prompt before soliciting user input.

## Customizing the Prompt

This prompt can be configured by setting the [cmd2.Cmd.prompt][] instance attribute. This contains
the string which should be printed as a prompt for user input. See the
[getting_started.py](https://github.com/python-cmd2/cmd2/blob/main/examples/getting_started.py)
example for the simple use case of statically setting the prompt.

## Continuation Prompt

When a user types a [Multiline Command](./multiline_commands.md) it may span more than one line of
input. The prompt for the first line of input is specified by the `cmd2.Cmd.prompt` instance
attribute. The prompt for subsequent lines of input is defined by the `cmd2.Cmd.continuation_prompt`
attribute. See the
[getting_started.py](https://github.com/python-cmd2/cmd2/blob/main/examples/getting_started.py)
example for a demonstration of customizing the continuation prompt.

## Updating the prompt

If you wish to update the prompt between commands, you can do so using one of the
[Application Lifecycle Hooks](./hooks.md#application-lifecycle-hooks) such as a
[Postcommand hook](./hooks.md#postcommand-hooks). See
[python_scripting.py](https://github.com/python-cmd2/cmd2/blob/main/examples/python_scripting.py)
for an example of dynamically updating the prompt.

## Asynchronous Feedback

`cmd2` provides a function to deliver asynchronous feedback to the user without interfering with the
command line. This allows feedback to be provided while the user is still entering text at the
prompt.

- [cmd2.Cmd.add_alert][]

### Asynchronous Feedback Mechanisms

Alerts can interact with the CLI in two ways:

1. **Message Printing**: It can print a message directly above the current prompt line.
1. **Prompt Updates**: It can dynamically replace the text of the active prompt to reflect changing
   state.

!!! note

    To ensure the user interface remains accurate, a prompt update is ignored if the alert
    was created before the current prompt was rendered. This prevents older alerts from overwriting a newer
    prompt, though the alert's message will still be printed.

### Terminal Window Management

`cmd2` also provides a function to change the title of the terminal window.

- [cmd2.Cmd.set_window_title][]

Call this method on your application instance, for example `app.set_window_title("Working…")`. The
title is sent to the same terminal as that instance's main prompt, custom input prompts, and
`select()` menus, including while a command is running.

The method can be called from any thread. If no prompt is running, then the title is flushed before
the method returns, and output errors such as a closed terminal propagate to the caller. Such a
direct write from another thread isn't synchronized with other writers to the terminal, such as a
prompt which is just starting or finishing.

While a prompt or `select()` menu is running, the title is written on that prompt's event loop, even
when the method is called on that loop, so it doesn't interleave with rendering. The title appears
once the loop runs its next callback, which can be delayed while the loop is busy, for example in a
slow completer. If several titles are set before then, only the latest is written. Output errors are
ignored in that case so they can't disrupt the prompt.

Prompts use a dummy output when stdin or stdout isn't a terminal, or when the terminal couldn't be
set up. In that case, titles are written to the stdout the application was created with instead, if
that is a terminal, including while a command's output is redirected. Otherwise, no title is
emitted.

The easiest way to understand these functions is to see the
[async_printing.py](https://github.com/python-cmd2/cmd2/blob/main/examples/async_printing.py)
example for a demonstration.

## Bottom Toolbar

`cmd2` supports an optional, persistent bottom toolbar that is always visible at the bottom of the
terminal window while the application is waiting for input and while commands execute. Command
output appears above the toolbar.

### Enabling the Toolbar

To enable the toolbar, set `enable_bottom_toolbar=True` in the [cmd2.Cmd.__init__][] constructor:

```py
class App(cmd2.Cmd):
    def __init__(self):
        super().__init__(enable_bottom_toolbar=True)
```

### Customizing Toolbar Content

You can customize the content of the toolbar by overriding the [cmd2.Cmd.get_bottom_toolbar][]
method.

```py
from prompt_toolkit.formatted_text import AnyFormattedText


def get_bottom_toolbar(self) -> AnyFormattedText:
    return [
        ("ansigreen", "My Application Name"),
        ("", " - "),
        ("ansiyellow", "Current Status: Idle"),
    ]
```

### Refreshing the Toolbar

The toolbar is rendered by `prompt-toolkit` and is naturally redrawn whenever the prompt is
refreshed. If you want the toolbar to update automatically during input and command execution (for
example, to display a clock), you can set `refresh_interval` in the [cmd2.Cmd.__init__][]
constructor to a value greater than 0.0.

```py
class App(cmd2.Cmd):
    def __init__(self):
        super().__init__(refresh_interval=0.5)
```

See the
[getting_started.py](https://github.com/python-cmd2/cmd2/blob/main/examples/getting_started.py)
example for a demonstration of this technique. Run its `work 5` command to see the clock update
while the command prints output.

During command execution, `get_bottom_toolbar()` runs in a background UI thread. Keep the callback
fast and use a lock when reading state that a command or another thread modifies.

Do not run commands from `get_bottom_toolbar()`, such as through `PyBridge` or
`onecmd_plus_hooks()`. During a command, the callback runs at the same time as that command, and the
two share the application's state, such as `self.stdout`. A command run through `PyBridge` replaces
`self.stdout` while it runs, so output which the other command writes in that time is lost. Have the
callback read state which commands keep up to date instead.

!!! warning

    A command must not hold a lock which `get_bottom_toolbar()` acquires while it calls anything
    that pauses the toolbar: `read_input()`, `read_secret()`, `select()`, `ppaged()`, `do_shell()`,
    `run_editor()`, an embedded Python shell, or `suspend_bottom_toolbar()`. To pause the toolbar,
    `cmd2` waits for the refresh in progress to finish. A callback blocked on a lock the command is
    holding never finishes, so the application hangs. Copy what you need while holding the lock,
    release it, and then prompt or page.

If `get_bottom_toolbar()` raises an exception while a command is running, `cmd2` reports the error
once and the command carries on without the toolbar.

!!! note

    On a legacy Windows console, what a command prints while the toolbar is displayed has no colors
    or other styles. A legacy console is one which cannot process escape sequences: the Windows
    console host with "Use legacy console" selected in its properties, or the console of a version
    of Windows older than Windows 10. Windows Terminal and the console host as it comes are not
    legacy consoles, and output keeps its styles there. Output is styled on a legacy console too
    when `enable_bottom_toolbar` is `False`.

!!! tip

    If you want to show more realtime status information than fits in a toolbar, you can run your
    `cmd2` application inside a [Textual](https://textual.textualize.io/) application, next to
    widgets which display that information. See
    [Embedding in Textual](../examples/embedding_in_textual.md).

    The same technique can also draw the toolbar itself, in a widget of the Textual application. See
    [A Bottom Toolbar Which Stays While Commands Run](../examples/embedding_in_textual.md#a-bottom-toolbar-which-stays-while-commands-run)
    for an example, and for what it costs.

### Commands That Take Over the Terminal

While the toolbar is running, `ppaged()` uses a built-in pager which keeps the same toolbar visible
and refreshing instead of handing the terminal to an external pager. Short output is printed
directly above the toolbar, and longer output becomes a scrollable, searchable view. Set
`self.use_builtin_pager = False` to opt out and use your configured external `pager`/`pager_chop`
commands. See [Built-in pager](./os.md#built-in-pager) for the key bindings and full details.

cmd2 temporarily hides the toolbar for external pagers, Python environments, and shell commands. It
also hides it while a command's output is piped to another process, since that process may be
interactive, as `less` and `fzf` are. It restores the toolbar when those operations finish.

[cmd2.Cmd.read_input][] and [cmd2.Cmd.read_secret][] keep the toolbar visible, and it continues to
refresh at the same `refresh_interval` as the main prompt, so a clock or status display does not go
stale while your command waits for input. [cmd2.Cmd.select][] does not yet show one, because
prompt-toolkit's `choice()` has no way to configure a refresh interval and its toolbar would go
stale while the selection sits idle.

For custom terminal UIs, calls to `input()`, or subprocesses your own command code starts, use
[cmd2.Cmd.suspend_bottom_toolbar][]:

```py
with self.suspend_bottom_toolbar():
    answer = input("Continue? ")
```

Use this context even if your application has no toolbar. If the built-in pager is open on another
thread, in the toolbar or in a display of its own, `suspend_bottom_toolbar()` closes the pager and
waits for the terminal before your code runs. If the pager has yet to show the text, cmd2 prints it
before handing over the terminal. Leaving the context does not reopen the pager. When a pipeline
takes over the terminal from the pager, cmd2 restores the original output stream after the pipeline
finishes.

Calls to `ppaged()` during the suspension use the [external pager](./os.md#external-pagers). If
suspensions nest or overlap, the toolbar comes back, and the built-in pager can open its own display
again, only after all suspensions end.

A command which runs on another thread closes no pager and hides no toolbar unless it suspends the
toolbar, even if its output is captured through `PyBridge` or redirected to a file. If it calls
`ppaged()` while the built-in pager is open, short output is there once the pager closes, and longer
output opens in a second pager on top of the first.

Suspending matters for subprocesses even when they only print. While the toolbar is displayed, the
terminal is in raw mode, so the kernel generates no signals from keystrokes. cmd2 sends `Ctrl-C` on
to its own process group, which reaches a subprocess your command started and waits on, but `Ctrl-\`
(`SIGQUIT`) does nothing, exactly as at the main prompt.

Output which stops in the middle of a line, such as `Working...` or a progress line redrawn with
carriage returns, stays on the screen and is continued by the output which follows it. A line still
unfinished when the command ends, or when the toolbar is hidden for one of the operations above, is
ended there, so whatever comes next starts on a new line. So is a line which another program, such
as a shell command, leaves unfinished when it gives the terminal back.

The command toolbar is used by the interactive command loop, including startup commands and scripts
launched from that loop. It is disabled for non-interactive input. Calls to `onecmd_plus_hooks()`
outside the command loop do not start a toolbar. The one exception is the built-in pager, which
shows the toolbar there too, for as long as it is open.

In a terminal whose `TERM` is `dumb` or `unknown`, such as the shell mode of Emacs, `prompt-toolkit`
draws a plain prompt without the toolbar, since such a terminal cannot move its cursor. `cmd2` then
shows no toolbar while commands run either, and `ppaged()` uses the external pager. This does not
apply where `self.stdout` is not `sys.stdout`, since `prompt-toolkit` then draws the prompt in full.
