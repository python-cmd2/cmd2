# MCP Server

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) is an open protocol through
which an AI assistant, such as Claude Code, calls tools which other programs provide. The
[mcp_server.py](https://github.com/python-cmd2/cmd2/blob/main/examples/mcp_server.py) example is a
`cmd2` application which, while its prompt is live, serves a description of its own commands over
MCP: which commands there are, what arguments each one takes, and which shortcuts, aliases and
macros can be typed. The person at the prompt asks an assistant connected to it for what they want
in plain English, and the assistant works out the command line from the application as it is at that
moment. The server never runs a command. It only describes them, and the person types the command
line which the assistant gives.

The example is one file in three parts. The first describes a `cmd2` application's commands as plain
data, from the parsers which `cmd2` already holds. The second, `McpServerMixin`, keeps that
description up to date and serves it from a worker thread, and can be copied into your own
application. The third is a pretend "fleet console", with servers, deployments and a plugin, which
gives the other two every kind of command to describe. Its commands only print what they would have
done. The description follows the application while it runs, so loading a `CommandSet`, disabling a
command or creating an alias changes what the assistant is told.

## Running the Example

The example needs `cmd2` 4.5.0 or later, which added [cmd2.Cmd.get_command_category][] and
[cmd2.Cmd.get_argparse_command_spec][], and the
[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), version 2 or later. The SDK is
not a dependency of `cmd2`. In a `cmd2` checkout it is in the `examples` dependency group, which is
not installed by default, so run:

```shell
uv run --group examples examples/mcp_server.py
```

When it starts, it says where its server is:

```text
Fleet console. MCP server: http://127.0.0.1:8765/mcp (describes commands, never runs them)
```

That is the address an assistant connects to. The server runs for as long as the command loop does,
and stops when you leave with `quit` or ++ctrl+d++. Two switches change it:

- `--mcp-port PORT` serves on another port. `0` lets the system choose a free one, and the intro
  shows which one it chose.
- `--no-mcp` runs the application without a server, and then the SDK isn't needed.

If the server can't start, for example because another program is using the port, the application
prints a warning which says why, and carries on without a server. Its intro then says
`Fleet console. No MCP server: see "mcp status".` At the prompt, `mcp status` says whether there is
a server, and which description it serves: its number, when it was built, and how many commands it
describes.

The example has been tried by hand on macOS, with the MCP Inspector, Claude Code and Claude Desktop;
on Windows 11, in Windows Terminal, with the MCP Inspector, Claude Code and the MCP SDK's own
client; and on Linux, with the SDK's own client.

## Connecting an Assistant

Start the example first, since a client connects to the running application. Write the address with
`127.0.0.1`, as below, and not with `localhost`. The server listens on the IPv4 address only, and
`localhost` can resolve to the IPv6 address first, where nothing is listening.

Three clients have been tried with the example, on macOS: Claude Code, Claude Desktop through the
`mcp-remote` bridge, and the MCP Inspector. Claude Code and the Inspector have also been tried on
Windows.

A client which stays connected while you quit the application and start it again works again without
being told anything. The server keeps no session for a client, so there is nothing to lose.

### Claude Code

Add the server to [Claude Code](https://code.claude.com/docs/en/mcp), then check that it is
connected:

```shell
claude mcp add --transport http fleet http://127.0.0.1:8765/mcp
claude mcp list
```

While the example is running, `claude mcp list` shows
`fleet: http://127.0.0.1:8765/mcp (HTTP) - ✔ Connected`. The first command adds the server at Claude
Code's default scope, which is local: it is available only in the project you run the command in.

### Claude Desktop

Claude Desktop starts each MCP server in its configuration as a program, and talks to it over its
standard input and output. It reaches the example through
[mcp-remote](https://github.com/geelen/mcp-remote), a program which passes those messages on to an
HTTP server. Add this to Claude Desktop's configuration file, which Settings → Developer → Edit
Config opens. If the file already has other settings, put `mcpServers` beside them.

```json
{
    "mcpServers": {
        "fleet": {
            "command": "/path/to/npx",
            "args": [
                "-y",
                "mcp-remote@0.17.2",
                "http://127.0.0.1:8765/mcp",
                "--transport",
                "http-only"
            ],
            "env": { "PATH": "/path/to:/usr/bin:/bin" }
        }
    }
}
```

`command` is the full path of `npx`, as `which npx` prints it, and `PATH` starts with the directory
it is in, so that `npx` finds `node` there. This is the form which was tried, with version 0.17.2 of
`mcp-remote` and Node.js 22 from nvm.

Claude Desktop starts the bridge when it opens, so start the example first, then quit Claude Desktop
and open it again. If you quit the example, a question asked meanwhile fails, and Claude says that
the server isn't responding. Once the example is running again, the next question works, without
anything done in Claude Desktop.

### MCP Inspector

The [MCP Inspector](https://github.com/modelcontextprotocol/inspector) checks the server without an
assistant. This lists the server's tools:

```shell
npx @modelcontextprotocol/inspector@latest --cli http://127.0.0.1:8765/mcp --method tools/list
```

It shows three tools, `list_commands`, `describe_command` and `list_shortcuts_aliases_macros`, each
marked `readOnlyHint: true`. Version 2 of the Inspector takes the server's address as an argument,
and its version 2.17.0 asks for Node.js `^22.23.4 || ^24.22.1 || >=26.12.1`; `@latest` keeps `npx`
from running an older version from its cache, which takes different switches.

## Trying It

With the example running and Claude Code connected, ask what to type at the fleet console's prompt
to do something. Each of these objectives was asked of Claude Code, which called `list_commands` and
`describe_command`, and answered with the command line below it. Claude Desktop, asked the same,
gave the same command lines.

- "Deploy version 2.1.0 of the api service to staging, without changing anything."

    ```text
    deploy api --version 2.1.0 --env staging --dry-run
    ```

- "Add the tags web and eu to the server web-2."

    ```text
    server tag add web-2 web eu
    ```

- "Run four replicas of the api service."

    ```text
    scale api 4
    ```

- "Restart the servers web-1, web-2 and db-1."

    ```text
    restart web-1 web-2 db-1
    ```

- "Back up the site service." The `backup` command exists only once its plugin is loaded. Asked
  before that, Claude Code answered `plugin load backups`, and said that the plugin's commands are
  not described until it is loaded. Asked after `plugin load backups`, it answered:

    ```text
    backup site
    ```

## How It Works

`cmd2` changes its command tables and parsers in place, on the main thread and without locks, and
builds a command's parser the first time it is asked for, so they are not safe to read from another
thread. The server answers requests on threads of its own, so it never reads them. Instead the mixin
builds a _snapshot_ on the main thread: a description of the whole application as plain data, in
frozen dataclasses. A snapshot is complete before it is published, by assigning it to the
application's `mcp_snapshot` attribute, and it is never changed afterwards. Each tool reads
`mcp_snapshot` once, and answers from that snapshot alone.

The snapshot is rebuilt at three moments, by three methods of [cmd2.Cmd][] which the mixin
overrides:

1.  When the outermost [cmd2.Cmd.cmdloop][] has run the preloop hooks and `preloop()`, and printed
    the intro, just before it runs the startup commands and reads the first line. This is the first
    description. The server starts before the preloop hooks, and until this moment it answers that
    the description has not been built yet, so nothing is described from before the application has
    finished starting, such as a command which `preloop()` hides. `cmd2` has no public method at
    this moment, so the mixin overrides `_cmdloop()`, which is private, and which `cmdloop()` calls
    then.
1.  Just before each top-level prompt, in [cmd2.Cmd.pre_prompt][]. This picks up what the
    application's own `pre_prompt()` changes.
1.  Whenever the outermost call of [cmd2.Cmd.onecmd_plus_hooks][] ends, whether it returns or
    raises. Every command goes through that method: one typed at the prompt, a startup command, each
    line of a script, and each command a Python script runs. A script is one outermost call, so the
    snapshot is rebuilt once, when the script ends. `cmd2` calls `pre_prompt()` only when input is a
    terminal, so when commands come from a pipe or a file, this is the only moment after the start.

It is never rebuilt while a command is in progress. A command may change the application part of the
way through and then undo the change, and an assistant would answer from a state which the prompt
never saw. That includes the continuation prompts of a
[multiline command](../features/multiline_commands.md), where `cmd2` calls `pre_prompt()` from
inside the command. The mixin counts the calls of `onecmd_plus_hooks()` in progress, and the one
method which rebuilds does nothing unless the count is zero. It overrides these methods, and
registers no [hooks](../features/hooks.md), because `cmd2` does not call its postparsing and command
finalization hooks in pairs: a blank line reaches only the finalization hooks, and a finalization
hook which raises stops the ones after it, so a count kept with hooks could be left wrong for good.

The outermost `cmdloop()` also calls `mcp_start()`, which serves the snapshot from a daemon thread
with the SDK's Streamable HTTP application and `uvicorn`, and calls `mcp_stop()` when the loop ends,
however it ends. A server which can't start is a warning, and the application carries on without
one. The server's threads never print. The records which `uvicorn` and the SDK log are kept by a
handler of the mixin's, and `mcp status` shows the last few of them.

The server has three tools. Each one is marked read-only, and each answer carries the snapshot's
`generation`, which goes up by one with each rebuild, and `built_at`, the time it was built:

- `list_commands` lists the commands by help category, in the order `help` shows them, each with its
  summary, whether a parser checks its arguments, and its subcommands as typed. It also lists the
  help topics which are not commands, and the rules for typing a command line: the terminators, the
  multiline commands, and whether output can be redirected.
- `describe_command` describes one command, or one subcommand given by its path as typed, such as
  `server tag add`. Append a subcommand's `typed` field to its parent's path for the next lookup.
  For example, `report "list all"` describes one subcommand whose name contains a space. The usage
  shows any positional arguments or `--` needed to run it at the prompt. A name which isn't there,
  including a hidden or disabled command, is an error which names the commands or subcommands which
  are.
- `list_shortcuts_aliases_macros` lists the shortcuts, the aliases and the macros, since each one
  changes what can be typed.

Until the first description has been built, or when a build fails and there is none, the answers of
`list_commands` and `list_shortcuts_aliases_macros` have an `error` which says why, and
`describe_command` is an error which says why. If a later rebuild fails, all three tools keep
serving the last successful description with its original `generation` and `built_at`. Their
`stale_reason` field reports the latest failure until a rebuild succeeds, when it returns to `null`.
A failed command lookup also tells the client when its description is out of date.

The server's instructions, which a client gives its model, say that the server describes the
commands of an application which a person is using, that it can't run them, and that the answer is a
command line for the person to type.

The snapshot holds the commands which `help` lists: hidden and disabled commands are left out, and
the built-in commands, such as `shell` and `history`, are described like any other, since they can
be typed too. Subcommands which `help` leaves out are left out too: one added with
`help=argparse.SUPPRESS`, and all of a command's subcommands where they were added with
`add_subparsers(help=argparse.SUPPRESS)`. A command's description holds its summary, its usage and
help as plain text wrapped at 100 columns without any escape sequence, its subcommands and whether
one of them must be given, which of its arguments exclude each other, and for each argument:

- its name, its metavar and its flags, such as `-n` and `--lines`, and its help
- whether it is required, and the fewest and the most values it takes
- whether it takes the rest of the line, as the last argument of `shell` does
- its default, its choices, no more than the first 1000 of them, and the name of its type
- whether it has choices which aren't listed
- whether its choices come from a choices provider or a completer, which is never called
- whether it may be given more than once

A command with no parser, such as a plain `do_*` method or one decorated with `@with_argument_list`,
is described by its docstring, and marked as having no parser: its arguments are free-form text. A
command which can't be described, for example because its parser can't be built, is still listed,
with the reason, and the others are described as usual.

This is the start of `build_snapshot()`, which the mixin calls to build each snapshot, without its
docstring:

```py
def build_snapshot(app: Cmd, generation: int, leave_out: Collection[str] = ()) -> Snapshot:
    commands: list[Command] = []
    descriptions: dict[str, Description] = {}
    quotes_kept: set[str] = set()
    visible = sorted(app.get_visible_commands(), key=DEFAULT_STR_SORT_KEY)
    included = [name for name in visible if name not in leave_out]
    for name in included:
        try:
            command, found, keeps_quotes = _describe_command(app, name)
        except Exception as exc:  # noqa: BLE001 - one command's failure is its own
            command, found = _failed_command(app, name, exc)
        else:
            if keeps_quotes:
                quotes_kept.add(command.name)
        commands.append(command)
        descriptions.update(found)
    # ... then the help topics, shortcuts, aliases, macros and the rules for typing a command line
```

`_describe_command()` finds each command's function, help category and parser with
[cmd2.Cmd.get_command_func][], [cmd2.Cmd.get_command_category][] and `command_parsers.get()`, and
whether argparse is given its arguments with their quotes with
[cmd2.Cmd.get_argparse_command_spec][], since that decides how a subcommand's name is typed. Then
`describe_parser()` walks the parser and its subcommands, describing each argument with
`describe_argument()`. All of it is in
[mcp_server.py](https://github.com/python-cmd2/cmd2/blob/main/examples/mcp_server.py).

## Using It in Your Own Application

Parts 1 and 2 of `mcp_server.py`, everything above "Part 3: The demonstration", are written to be
copied. Copy them into your application, add the MCP SDK, `mcp>=2`, to its dependencies, and put
`McpServerMixin` before `cmd2.Cmd` in the bases of your application's class:

```py
import sys

import cmd2


class MyApp(McpServerMixin, cmd2.Cmd):
    def __init__(self) -> None:
        super().__init__(
            mcp_name="my-app",  # the name the server gives itself to a client
            mcp_port=8766,  # the port to serve on; None runs without a server
            mcp_leave_out=["shell", "run_pyscript"],  # commands which are never described
        )


if __name__ == "__main__":
    sys.exit(MyApp().cmdloop())
```

The three keyword arguments are the mixin's own, and it passes every other one on to `cmd2.Cmd`.
Each is kept in an attribute of the same name. Give your application a port of its own, so that a
client's configuration can be written once. While it serves, `mcp_url` is its address, which the
fleet console prints from its `preloop()`, since `cmd2` calls that after the server has started.
`mcp_status()` returns the lines which the fleet console's `mcp status` command prints.

Each argument's default and each command's help text are served as they are, so in a command which
is described, don't default an argument to a secret, for example one read from the environment: read
the secret inside the command instead, or leave the command out with `mcp_leave_out`.

The mixin asks a few things of your application:

- It comes before `cmd2.Cmd` in the bases, so that its `cmdloop()`, `_cmdloop()`, `pre_prompt()` and
  `onecmd_plus_hooks()` are the ones which are called. `_cmdloop()` is a private method of
  `cmd2.Cmd`, which a later version of `cmd2` may change.
- If your application overrides `cmdloop()`, `pre_prompt()` or `onecmd_plus_hooks()`, the override
  calls `super()`, and passes every argument on.
- Apart from setting `mcp_name`, `mcp_port` and `mcp_leave_out`, your application defines no method
  or attribute whose name starts with `mcp_` or `_mcp_`, since the mixin's own names start that way.
  The handler of an `mcp status` subcommand would usually be named `mcp_status()`, and would replace
  the mixin's `mcp_status()`, so the fleet console names its handler `mcp_show_status()`.
- An override of `pre_prompt()` which changes which commands exist or are visible does so first, and
  calls `super().pre_prompt()` last, because the mixin rebuilds the description inside its own
  `pre_prompt()`:

    ```py
    def pre_prompt(self) -> None:
        if self.maintenance_due():
            self.disable_category("Deployments", "Deployments are disabled during maintenance.")
        super().pre_prompt()  # last: the description is rebuilt here
    ```

- An override of `onecmd_plus_hooks()` leaves the commands alone after `super()` returns, since the
  mixin rebuilds the description as its own `onecmd_plus_hooks()` ends.
- Logging is set up before the command loop starts. The mixin changes the `uvicorn` and `mcp`
  loggers when the server starts, and puts back what it found when the server stops, so a logging
  configuration applied in between can let the server's records reach the terminal, and is partly
  undone when the server stops.
- An application which doesn't use `cmdloop()` calls `mcp_start()` itself before it runs commands,
  and `mcp_stop()` when it has finished, in a `finally`. `mcp_start()` builds the first description
  and starts the server.

## Limits and Safety

- **How fresh the description is.** The server rebuilds the description at each top-level prompt and
  at the end of each outermost command. A change made part of the way through a long command or a
  script, or at the continuation prompt of a multiline command, shows when the outermost command
  ends and the rebuild succeeds. A change made by another thread shows at the next successful
  rebuild. A command run by calling `onecmd()` directly, and not through `onecmd_plus_hooks()`, does
  not refresh it.
- **A command loop inside a command.** An application which calls its own `cmdloop()` from inside
  one of its commands is inside that command for as long as the inner loop runs. The description is
  not refreshed until the outer command returns, and the inner loop neither starts nor stops the
  server.
- **Your own `pre_prompt()`.** One which changes the commands after it calls `super().pre_prompt()`
  has changed them too late for that prompt. The description catches up when the next command ends.
- **Logging.** While the server runs, the records which `uvicorn` and the SDK log, on the loggers
  `uvicorn` and `mcp`, don't reach the handlers on the root logger. If you want them, attach a
  handler to those loggers yourself. Such a handler keeps working, and **if it writes to the
  terminal, the server's records appear on the terminal,** over the prompt or a running command.
  Send it to a file.
- **Dynamic choices.** An argument whose choices come from a choices provider or a completer is
  marked as having dynamic choices, but its choices aren't listed. The provider is your
  application's code, and the describing code never calls it.
- **Long lists of choices.** No more than the first 1000 of an argument's choices are listed, so
  that `choices=range(2**32)` costs no more to describe than a short list, and an argument with more
  is marked as having choices which aren't listed. Choices which are an iterator aren't listed at
  all, since listing them would use up what `argparse` checks each value against, and are marked the
  same way.
- **Commands with no parser.** A command with no parser is described by its docstring alone.
- **The cost of rebuilding.** Rebuilding takes time in proportion to the number of parsers, and in a
  terminal session it happens twice for each command: when the command ends, and before the next
  prompt. It was measured at about 0.6 ms a parser on an Apple silicon Mac, which is about 20 ms a
  command for a bare `cmd2.Cmd`. An application with hundreds of parsers may want to rebuild less
  often.
- **No authentication.** The server listens on `127.0.0.1` only, so it can be reached from this
  machine and not from the network, but any program or user on this machine can read what it serves.
  That includes the values of your aliases and macros, which sometimes hold things a person wouldn't
  want read. It also includes each argument's default and each command's help text, which are served
  as they are. Don't default an argument of a command which is described to a secret, for example
  one read from the environment: read the secret inside the command instead, or leave the command
  out with `mcp_leave_out`.
- **It describes, and doesn't run.** A server which ran commands for an assistant would need the
  person to confirm each one, and a list of the commands it is allowed to run. That is a different
  design.
