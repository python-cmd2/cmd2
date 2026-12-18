"""A fleet console with read-only command discovery over the Model Context Protocol.

Run `uv run --extra mcp examples/mcp_server.py` from a cmd2 checkout. Connect a Streamable HTTP client to
the address printed at startup. Use --mcp-port 0 to request an available port or --no-mcp to run without the server.
Try "plugin load backups" or "maintenance on", then ask the client to list the available commands again.
"""

import argparse
import importlib
import sys
from typing import Any

import cmd2
from cmd2 import Choices, Cmd2ArgumentParser

DEFAULT_PORT = 8765
SERVERS = "Servers"
DEPLOYMENTS = "Deployments"
PLUGINS = "Plugins"
MCP = "MCP"


class BackupCommands(cmd2.CommandSet):
    """Two commands which exist only while "plugin load backups" is in effect."""

    DEFAULT_CATEGORY = PLUGINS

    backup_parser = Cmd2ArgumentParser(description="Back up a service.")
    backup_parser.add_argument("service", help="the service to back up")

    @cmd2.with_argparser(backup_parser)
    def do_backup(self, args: argparse.Namespace) -> None:
        """Back up a service."""
        self._cmd.poutput(f"Would back up {args.service}.")

    restore_parser = Cmd2ArgumentParser(description="Restore a service from its latest backup.")
    restore_parser.add_argument("service", help="the service to restore")

    @cmd2.with_argparser(restore_parser)
    def do_restore(self, args: argparse.Namespace) -> None:
        """Restore a service from its latest backup."""
        self._cmd.poutput(f"Would restore {args.service} from its latest backup.")


class FleetConsole(cmd2.Cmd):
    """A pretend fleet console, which serves a description of its own commands over MCP."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Pass every argument on; the CommandSet is loaded by "plugin load", so none is loaded at the start."""
        super().__init__(*args, auto_load_commands=False, **kwargs)
        self.prompt = "fleet> "
        self.servers: dict[str, dict[str, Any]] = {
            "web-1": {"region": "us-east", "tags": {"web"}},
            "web-2": {"region": "eu-west", "tags": {"web"}},
            "db-1": {"region": "us-east", "tags": {"db"}},
        }
        self.deployments: dict[str, str] = {"api": "1.4.2", "site": "2.0.0"}  # service -> the version which is deployed
        self.backups = BackupCommands()

    def preloop(self) -> None:
        """Show the address assigned to the running server, including when the port was chosen automatically."""
        super().preloop()
        url = self.mcp_url
        if url is not None:
            self.poutput(f"Fleet console. MCP server: {url} (describes commands, never runs them)")
        else:
            self.poutput('Fleet console. No MCP server: see "mcp status".')

    def server_names(self) -> Choices:
        """Complete a server's name from the pretend fleet. A choices provider, so it is flagged and never called."""
        return Choices.from_values(sorted(self.servers))

    # -- Servers: subcommands, one nested two deep, and a choices provider ----------------------------------------------

    server_parser = Cmd2ArgumentParser(description="Manage the servers of the fleet.")
    server_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.with_argparser(server_parser)
    @cmd2.with_category(SERVERS)
    def do_server(self, args: argparse.Namespace) -> None:
        """Manage the servers of the fleet."""
        args.cmd2_subcommand_func(args)

    server_list_parser = Cmd2ArgumentParser(description="List the servers.")

    @cmd2.as_subcommand_to("server", "list", server_list_parser, help="list the servers")
    def server_list(self, _: argparse.Namespace) -> None:
        """List the servers."""
        for name, server in sorted(self.servers.items()):
            self.poutput(f"{name}  {server['region']}  {','.join(sorted(server['tags']))}")

    server_add_parser = Cmd2ArgumentParser(description="Add a server.")
    server_add_parser.add_argument("name", help="the new server's name")
    server_add_parser.add_argument("--region", default="us-east", help="where the server runs")

    @cmd2.as_subcommand_to("server", "add", server_add_parser, help="add a server")
    def server_add(self, args: argparse.Namespace) -> None:
        """Add a server."""
        self.servers[args.name] = {"region": args.region, "tags": set()}
        self.poutput(f"Would add {args.name} in {args.region}.")

    server_tag_parser = Cmd2ArgumentParser(description="Change a server's tags.")
    server_tag_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.as_subcommand_to("server", "tag", server_tag_parser, help="change a server's tags")
    def server_tag(self, args: argparse.Namespace) -> None:
        """Change a server's tags."""
        args.cmd2_subcommand_func(args)

    server_tag_add_parser = Cmd2ArgumentParser(description="Add tags to a server.")
    server_tag_add_parser.add_argument("name", choices_provider=server_names, help="the server")
    server_tag_add_parser.add_argument("tag", nargs="+", help="the tags to add")

    @cmd2.as_subcommand_to("server tag", "add", server_tag_add_parser, help="add tags")
    def server_tag_add(self, args: argparse.Namespace) -> None:
        """Add tags to a server."""
        self.poutput(f"Would tag {args.name} with {', '.join(args.tag)}.")

    server_tag_remove_parser = Cmd2ArgumentParser(description="Remove a tag from a server.")
    server_tag_remove_parser.add_argument("name", choices_provider=server_names, help="the server")
    server_tag_remove_parser.add_argument("tag", help="the tag to remove")

    @cmd2.as_subcommand_to("server tag", "remove", server_tag_remove_parser, help="remove a tag")
    def server_tag_remove(self, args: argparse.Namespace) -> None:
        """Remove a tag from a server."""
        self.poutput(f"Would remove the tag {args.tag} from {args.name}.")

    # -- Servers: an nargs range -----------------------------------------------------------------------------------------

    restart_parser = Cmd2ArgumentParser(description="Restart one to three servers.")
    restart_parser.add_argument("name", nargs=(1, 3), choices_provider=server_names, help="the servers to restart")

    @cmd2.with_argparser(restart_parser)
    @cmd2.with_category(SERVERS)
    def do_restart(self, args: argparse.Namespace) -> None:
        """Restart one to three servers."""
        self.poutput(f"Would restart {', '.join(args.name)}.")

    # -- Servers: @with_argument_list, and a plain do_* command -----------------------------------------------------------

    @cmd2.with_argument_list
    @cmd2.with_category(SERVERS)
    def do_note(self, args: list[str]) -> None:
        """Keep a note about the fleet. Takes the rest of the line."""
        self.poutput(f"Would keep the note: {' '.join(args)}")

    @cmd2.with_category(SERVERS)
    def do_status(self, _: cmd2.Statement) -> None:
        """Show how big the fleet is."""
        self.poutput(f"{len(self.servers)} servers, {len(self.deployments)} deployed services.")

    # -- Deployments: a positional, a required option, choices with a default, a flag; a type and exclusive options -----

    deploy_parser = Cmd2ArgumentParser(description="Deploy a version of a service.")
    deploy_parser.add_argument("service", help="the service to deploy")
    deploy_parser.add_argument("--version", required=True, help="the version to deploy")
    deploy_parser.add_argument("--env", choices=["dev", "staging", "prod"], default="dev", help="where to deploy it")
    deploy_parser.add_argument("--dry-run", action="store_true", help="only say what would happen")

    @cmd2.with_argparser(deploy_parser)
    @cmd2.with_category(DEPLOYMENTS)
    def do_deploy(self, args: argparse.Namespace) -> None:
        """Deploy a version of a service."""
        self.poutput(f"Would deploy {args.service} {args.version} to {args.env}{' (dry run)' if args.dry_run else ''}.")

    logs_parser = Cmd2ArgumentParser(description="Show a service's logs.")
    logs_parser.add_argument("service", help="the service whose logs to show")
    logs_parser.add_argument("-n", "--lines", type=int, default=10, help="how many lines to show")
    logs_group = logs_parser.add_mutually_exclusive_group()
    logs_group.add_argument("--follow", action="store_true", help="keep showing new lines")
    logs_group.add_argument("--since", help="show lines since this time, such as 10m")

    @cmd2.with_argparser(logs_parser)
    @cmd2.with_category(DEPLOYMENTS)
    def do_logs(self, args: argparse.Namespace) -> None:
        """Show a service's logs."""
        what = "follow" if args.follow else f"since {args.since}" if args.since else f"last {args.lines} lines"
        self.poutput(f"Would show the logs of {args.service}: {what}.")

    @cmd2.with_annotated
    @cmd2.with_category(DEPLOYMENTS)
    def do_scale(self, service: str, replicas: int) -> None:
        """Set how many replicas of a service run."""
        self.poutput(f"Would scale {service} to {replicas} replicas.")

    # -- Plugins: a CommandSet loaded and unloaded while the application runs; a category disabled and enabled ---------

    plugin_parser = Cmd2ArgumentParser(description="Load and unload plugins.")
    plugin_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.with_argparser(plugin_parser)
    @cmd2.with_category(PLUGINS)
    def do_plugin(self, args: argparse.Namespace) -> None:
        """Load and unload plugins."""
        args.cmd2_subcommand_func(args)

    plugin_load_parser = Cmd2ArgumentParser(description="Load a plugin, which adds commands.")
    plugin_load_parser.add_argument("name", choices=["backups"], help="the plugin to load")

    @cmd2.as_subcommand_to("plugin", "load", plugin_load_parser, help="load a plugin")
    def plugin_load(self, _: argparse.Namespace) -> None:
        """Load the backups plugin, which adds "backup" and "restore"."""
        # Asked first, so that any error which registering raises is a real one, and reaches cmd2's handler as it is.
        if self.backups in self.find_commandsets(BackupCommands):
            self.pwarning("The backups plugin is loaded already.")
            return
        self.register_command_set(self.backups)
        self.poutput("Loaded the backups plugin: backup, restore.")

    plugin_unload_parser = Cmd2ArgumentParser(description="Unload a plugin, which removes its commands.")
    plugin_unload_parser.add_argument("name", choices=["backups"], help="the plugin to unload")

    @cmd2.as_subcommand_to("plugin", "unload", plugin_unload_parser, help="unload a plugin")
    def plugin_unload(self, _: argparse.Namespace) -> None:
        """Unload the backups plugin."""
        # Asked first: unregistering a command set which is not registered does nothing, and says nothing.
        if self.backups not in self.find_commandsets(BackupCommands):
            self.pwarning("The backups plugin is not loaded.")
            return
        self.unregister_command_set(self.backups)
        self.poutput("Unloaded the backups plugin.")

    maintenance_parser = Cmd2ArgumentParser(description="Turn maintenance on, which disables the deployment commands.")
    maintenance_parser.add_argument("state", choices=["on", "off"], help="on disables the Deployments category")

    @cmd2.with_argparser(maintenance_parser)
    @cmd2.with_category(PLUGINS)
    def do_maintenance(self, args: argparse.Namespace) -> None:
        """Turn maintenance on or off. While it is on, the Deployments commands are disabled."""
        if args.state == "on":
            self.disable_category(DEPLOYMENTS, "Deployments are disabled during maintenance.")
        else:
            self.enable_category(DEPLOYMENTS)
        self.poutput(f"Maintenance is {args.state}.")

    # -- MCP: the server's own command -------------------------------------------------------------------------------------

    mcp_parser = Cmd2ArgumentParser(description="The MCP server which describes these commands.")
    mcp_parser.add_subparsers(title="subcommands", required=True)

    @cmd2.with_argparser(mcp_parser)
    @cmd2.with_category(MCP)
    def do_mcp(self, args: argparse.Namespace) -> None:
        """The MCP server which describes these commands."""
        args.cmd2_subcommand_func(args)

    mcp_status_parser = Cmd2ArgumentParser(description="Say whether there is a server, and what it serves.")

    @cmd2.as_subcommand_to("mcp", "status", mcp_status_parser, help="say whether there is a server")
    def mcp_show_status(self, _: argparse.Namespace) -> None:
        """Print the server's status."""
        for line in self.mcp_status():
            self.poutput(line)


def main(argv: list[str] | None = None) -> int:
    """Run the fleet console, with the server unless --no-mcp is given. Returns the exit status of the program."""
    parser = argparse.ArgumentParser(
        description="A pretend fleet console which serves a description of its commands over MCP."
    )
    parser.add_argument("--mcp-port", type=int, default=DEFAULT_PORT, help=f"the port to serve on (default {DEFAULT_PORT})")
    parser.add_argument("--no-mcp", action="store_true", help="run without the server")
    args = parser.parse_args(argv)
    if not args.no_mcp:
        try:
            # mcp.server.mcpserver, which only version 2 of the SDK has, as the start asks for it: "mcp" alone lets
            # version 1 through, and the console would start without a server.
            importlib.import_module("mcp.server.mcpserver")
        except ImportError:
            # No application exists yet, so there is no cmd2 output method to use.
            sys.stderr.write(
                "This example needs version 2 of the MCP SDK: uv run --extra mcp examples/mcp_server.py "
                "(or pass --no-mcp to run without the server)\n"
            )
            return 1
    app = FleetConsole(mcp_port=None if args.no_mcp else args.mcp_port, mcp_name="Fleet console", allow_cli_args=False)
    return app.cmdloop()


if __name__ == "__main__":
    sys.exit(main())
