# MCP Server

A running `cmd2` application can tell an assistant which commands are available, how to call them,
and which aliases the person at the prompt can type. It exposes one read-only tool, `help`, over the
[Model Context Protocol](https://modelcontextprotocol.io) (MCP). The tool answers in plain text, as
the application's own `help` command does, and cannot run a command. The assistant can use it to
suggest a command line for the person to review and run.

## Enable the server

Install the optional MCP extra in the application's environment.

```shell
pip install "cmd2[mcp]"
```

Pass a port to [cmd2.Cmd][] to serve command descriptions over Streamable HTTP.

```python
import cmd2


class App(cmd2.Cmd):
    def __init__(self) -> None:
        super().__init__(mcp_port=8765, mcp_name="My console", mcp_leave_out={"internal"})

    def preloop(self) -> None:
        super().preloop()
        if self.mcp_url:
            self.poutput(f"Connect your MCP client to {self.mcp_url}")


if __name__ == "__main__":
    App().cmdloop()
```

With these settings, the URL is `http://127.0.0.1:8765/mcp`. Specify port `0` to let the system
choose a free port. The default, `mcp_port=None`, disables MCP entirely, so a base installation can
run the same application without the extra. `mcp_name` identifies the server to clients.
`mcp_leave_out` excludes named top-level commands and their subcommands from discovery.

The outermost [cmd2.Cmd.cmdloop][] starts the listener before the preloop hooks and stops it when
the loop exits, even if a command called that loop. If startup fails, the application reports the
reason and the prompt remains usable. [cmd2.Cmd.mcp_url][] gives the URL while the server is
listening. [cmd2.Cmd.mcp_status][] returns lines suitable for display, including startup problems
and the state of the command description.

While any `cmd2` MCP server is running, records on the process-wide `mcp` and `uvicorn` loggers stop
propagating to the root logger so they do not interrupt the prompt. `mcp_status()` includes recent
records from these loggers across all server runs in the process. Handlers attached directly to
either logger still receive records. To keep a log, configure a file handler before starting the
server. When the last server worker exits, `cmd2` restores the original propagation settings.

## Discover commands

The `help` tool takes one optional argument, `command`.

- With no command, it lists the visible commands by help category, each with its summary and its
  subcommands. The list is followed by the help topics which are not commands, the shortcuts, the
  current definitions of aliases and macros, and the rules for entering command lines.
- With a command or subcommand path such as `server tag add`, it returns that command's usage and
  help text, as `help server tag add` shows them at the prompt. For commands without a parser, it
  returns the docstring. It never calls a `help_*()` method, whose text may be computed. For a
  command or a help topic which has one, it says to type `help` and the name at the prompt.

Help text does not say everything about an argument. After a command's help, the tool adds a line
for each argument about which something is missing: choices that a metavar hides, the type, the
parser default, whether an option can be repeated, and whether the application supplies or completes
the values. It never calls application completers or choices providers. For example, this is the
answer for a `deploy` command whose `--env` option has the metavar `ENV`.

```text
Usage: deploy [-h] --version VERSION [--env ENV] [--dry-run] service

Deploy a version of a service.

Positional Arguments:
  service            the service to deploy

Options:
  -h, --help         show this help message and exit
  --version VERSION  the version to deploy
  --env ENV          where to deploy it
  --dry-run          only say what would happen

What the help above does not show:
  service: its values come from the application and are not listed here
  --env: one of dev, staging, prod; parser default "dev"
```

The tool also adds these where they apply:

- The usage which `argparse` would build, for a parser with a `usage` of its own. That shows which
  options are required and which exclude each other, even if yours does not.
- The required options of the commands above a subcommand. For `db --host HOST table drop`, the help
  of `db table drop` does not mention `--host`.
- The names of a command's subcommands, and whether one is required.

Help text is rendered at a fixed width of 100 columns, whatever the size of the terminal. Hidden
arguments and subcommands, whose help is `argparse.SUPPRESS`, are left out.

Each answer is read from a snapshot built on the application's command thread. The first snapshot
includes changes made in `preloop()`. It refreshes before each prompt for a command, once the
application's `pre_prompt()` has returned, and after each command, including when input comes from a
file or pipe. This is also true of a loop which a command opens. A command which another command
runs does not refresh it by itself: when a script loads a command set, clients see its commands once
the whole script finishes. If a refresh fails, clients can still use the last successful snapshot.
Each answer then begins with a line which says that the description is out of date, and why.

A refresh renders the help of a command again only if its parser has changed since the last one. Any
change to the parser's arguments, groups, subcommands, usage, description, or epilog counts. If your
parser class overrides `format_help()` to add text which changes by itself, clients keep seeing the
text from the first time.

A command normally builds its parser when it is first used, which includes asking for its help or
completing its arguments. Discovery does not change that. When the server starts, it builds a parser
of its own to describe each command which has none yet, by calling the function given to
[cmd2.with_argparser][] if it was given one. Once the command has built its parser, the description
comes from that one. So if such a function reads something which another command sets, clients see
what it was at startup until the command is first used. If the function raises an exception or calls
`sys.exit()`, the description says so, and it is not called again until then. For values which
change, use a `choices_provider`.

Hidden, disabled, and explicitly excluded commands are omitted from command discovery, and so are
shortcuts to them. The listener binds to IPv4 loopback and has no authentication. Other users and
processes on the same machine can read the published metadata, including help text, parser defaults,
and alias and macro expansions. Check those values for secrets before enabling discovery. Excluding
a command does not redact an alias or macro that mentions it.

## Embedded command loops

An application that supplies its own loop can manage the listener explicitly. Configure a port when
constructing the application, then call `mcp_start()` on the command thread so it can read the
application's parsers. Run commands through `onecmd_plus_hooks()` on that thread to refresh the
snapshot after each command. Commands which run on another thread do not refresh it. When you start
the listener yourself, you also own its shutdown, including if you call `cmdloop()` while it is
running.

```python
import cmd2

app = cmd2.Cmd(mcp_port=0)
try:
    app.mcp_start()
    print(app.mcp_url)
    app.onecmd_plus_hooks("help")
finally:
    app.mcp_stop()
```

To try a client against an application with nested subcommands and a plugin, run the
[Fleet console example](../examples/mcp_server.md).
