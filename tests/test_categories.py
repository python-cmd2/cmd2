"""Tests help categories for Cmd and CommandSet objects."""

import argparse

import cmd2
from cmd2 import (
    Cmd2ArgumentParser,
    CommandSet,
    with_argparser,
    with_category,
)


class NoCategoryCmd(cmd2.Cmd):
    """Example to demonstrate a Cmd-based class which does not define its own DEFAULT_CATEGORY.

    Its commands will inherit the parent class's DEFAULT_CATEGORY.
    """

    def do_inherit(self, _: cmd2.Statement) -> None:
        """This function has a docstring.

        Since this class does NOT define its own DEFAULT_CATEGORY,
        this command will show in cmd2.Cmd.DEFAULT_CATEGORY
        """


class CategoryCmd(cmd2.Cmd):
    """Example to demonstrate custom DEFAULT_CATEGORY in a Cmd-based class.

    It also includes functions to fully exercise Cmd._build_command_info.
    """

    DEFAULT_CATEGORY = "CategoryCmd Commands"

    def do_cmd_command(self, _: cmd2.Statement) -> None:
        """The cmd command.

        Since this class DOES define its own DEFAULT_CATEGORY,
        this command will show in CategoryCmd.DEFAULT_CATEGORY
        """

    @with_argparser(Cmd2ArgumentParser(description="Overridden quit command"))
    def do_quit(self, _: argparse.Namespace) -> None:
        """This function overrides the cmd2.Cmd quit command.

        Since this override does not use the with_category decorator,
        it will be in CategoryCmd.DEFAULT_CATEGORY and not cmd2.Cmd.DEFAULT_CATEGORY.
        """

    @with_category(cmd2.Cmd.DEFAULT_CATEGORY)
    @with_argparser(Cmd2ArgumentParser(description="Overridden shortcuts command"))
    def do_shortcuts(self, _: argparse.Namespace) -> None:
        """This function overrides the cmd2.Cmd shortcut command.

        It also uses the with_category decorator to keep shortcuts in
        cmd2.Cmd.DEFAULT_CATEGORY for the parent class.
        """

    def do_has_help_func(self, _: cmd2.Statement) -> None:
        """This command has a help function."""

    def help_has_help_func(self) -> None:
        """Help function for the has_help_func command."""
        self.poutput("has_help_func help text.")

    def help_coding(self) -> None:
        """This help function not tied to a command.

        It will be in help topics.
        """
        self.poutput("Read a book.")


def test_no_category_cmd() -> None:
    app = NoCategoryCmd()
    cmds_cats, _help_topics = app._build_command_info()
    assert "inherit" in cmds_cats[cmd2.Cmd.DEFAULT_CATEGORY]


def test_category_cmd() -> None:
    app = CategoryCmd()
    cmds_cats, help_topics = app._build_command_info()

    assert "cmd_command" in cmds_cats[CategoryCmd.DEFAULT_CATEGORY]
    assert "quit" in cmds_cats[CategoryCmd.DEFAULT_CATEGORY]
    assert "shortcuts" in cmds_cats[cmd2.Cmd.DEFAULT_CATEGORY]
    assert "has_help_func" in cmds_cats[CategoryCmd.DEFAULT_CATEGORY]
    assert "coding" in help_topics


class NoCategoryCommandSet(CommandSet[cmd2.Cmd]):
    """Example to demonstrate a CommandSet which does not define its own DEFAULT_CATEGORY.

    Its commands will inherit the parent class's DEFAULT_CATEGORY.
    """

    def do_inherit(self, _: cmd2.Statement) -> None:
        """This function has a docstring.

        Since this class does NOT define its own DEFAULT_CATEGORY,
        this command will show in CommandSet.DEFAULT_CATEGORY
        """


class CategoryCommandSet(CommandSet[cmd2.Cmd]):
    """Example to demonstrate custom DEFAULT_CATEGORY in a CommandSet."""

    DEFAULT_CATEGORY = "CategoryCommandSet Commands"

    def do_cmdset_command(self, _: cmd2.Statement) -> None:
        """The cmdset command.

        Since this class DOES define its own DEFAULT_CATEGORY,
        this command will show in CategoryCommandSet.DEFAULT_CATEGORY
        """


def test_no_category_command_set() -> None:
    app = cmd2.Cmd()
    app.register_command_set(NoCategoryCommandSet())
    cmds_cats, _help_topics = app._build_command_info()
    assert "inherit" in cmds_cats[CommandSet.DEFAULT_CATEGORY]


def test_category_command_set() -> None:
    app = cmd2.Cmd()
    app.register_command_set(CategoryCommandSet())
    cmds_cats, _help_topics = app._build_command_info()
    assert "cmdset_command" in cmds_cats[CategoryCommandSet.DEFAULT_CATEGORY]


class _PlainMixin:
    """Defines a command and has no DEFAULT_CATEGORY of its own."""

    def do_from_mixin(self, _: cmd2.Statement) -> None:
        """A command from a plain mixin."""


class _CategorySet(cmd2.CommandSet):
    DEFAULT_CATEGORY = "Set Commands"

    def do_from_set(self, _: cmd2.Statement) -> None:
        """A command from a command set."""


class _CategoryApp(_PlainMixin, cmd2.Cmd):
    DEFAULT_CATEGORY = "App Commands"

    @cmd2.with_category("Chosen")
    def do_chosen(self, _: cmd2.Statement) -> None:
        """A command with a category of its own."""

    def do_own(self, _: cmd2.Statement) -> None:
        """A command of the application's class."""


def _category(app: cmd2.Cmd, command: str) -> str:
    func = app.get_command_func(command)
    assert func is not None
    return app.get_command_category(func)


def test_get_command_category_given_by_the_command() -> None:
    assert _category(_CategoryApp(), "chosen") == "Chosen"


def test_get_command_category_of_the_defining_class() -> None:
    app = _CategoryApp(command_sets=[_CategorySet()])
    assert _category(app, "own") == "App Commands"
    assert _category(app, "help") == "Cmd2 Commands"
    assert _category(app, "from_set") == "Set Commands"


def test_get_command_category_falls_back_to_the_application() -> None:
    # _PlainMixin has no DEFAULT_CATEGORY, so the application's class decides.
    assert _category(_CategoryApp(), "from_mixin") == "App Commands"


def test_the_private_name_is_gone() -> None:
    assert not hasattr(cmd2.Cmd, "_get_command_category")
