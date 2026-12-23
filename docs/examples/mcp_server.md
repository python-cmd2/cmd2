# MCP Fleet Console

The [Fleet console](https://github.com/python-cmd2/cmd2/blob/main/examples/mcp_server.py) is a
pretend deployment CLI that enables the built-in [MCP server](../features/mcp_server.md). Its
commands operate on an in-memory fleet. Run it from a checkout.

```shell
uv run --extra mcp examples/mcp_server.py
```

The console prints the address a Streamable HTTP client can connect to.

```text
Fleet console. MCP server: http://127.0.0.1:8765/mcp (describes commands, never runs them)
```

Try `--mcp-port 0` to have the system choose a port, or `--no-mcp` to run the CLI without the server
or its optional dependencies. At the `fleet>` prompt, `mcp status` prints the server state and
details about the current command description. Quit the console to stop the server.

## Connect a client

### Claude Code

With the console running, add the printed URL to an MCP client. For example, to connect
[Claude Code](https://code.claude.com/docs/en/mcp) on the default port, run these commands in
another terminal.

```shell
claude mcp add --transport http fleet http://127.0.0.1:8765/mcp
claude mcp list
```

### Claude Desktop

Claude Desktop can launch the [mcp-remote](https://github.com/geelen/mcp-remote) bridge to forward
requests to the console's HTTP listener. In **Settings → Developer → Edit Config**, add the `fleet`
entry to `mcpServers`. The example below uses the macOS configuration tested with Node.js 22.
Replace `/path/to/npx` with the full path printed by `which npx` and `/path/to` with the directory
containing `node`.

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

Start the console before reopening Claude Desktop so the bridge can connect.

### MCP Inspector

You can also call the server's one tool, `help`, with the
[MCP Inspector](https://github.com/modelcontextprotocol/inspector). The first command lists the
console's commands. The second returns the help for `deploy`.

```shell
npx @modelcontextprotocol/inspector@latest --cli http://127.0.0.1:8765/mcp \
    --method tools/call --tool-name help
npx @modelcontextprotocol/inspector@latest --cli http://127.0.0.1:8765/mcp \
    --method tools/call --tool-name help --tool-arg command=deploy
```

## Try it

Ask the assistant how to deploy version `2.1.0` of service `api` to staging as a dry run. It can
read the help for `deploy` and suggest a command for you to type.

```text
fleet> deploy api --version 2.1.0 --env staging --dry-run
Would deploy api 2.1.0 to staging (dry run).
```

Try `plugin load backups`, then ask how to back up the site service. The new `backup` and `restore`
commands are now discoverable. Enter `maintenance on` and ask which deployment commands are
available. The disabled commands disappear until you enter `maintenance off`.
