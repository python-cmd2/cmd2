"""The ways the bottom toolbar can be rendered.

The toolbar is disabled by default. An enabled toolbar is drawn in one of two ways. Legacy
rendering redraws it with the prompt, as cmd2 always has. Reserved rendering, which is
experimental, keeps the bottom rows of the terminal for it, so that it stays in place while
output scrolls above it.

The two modes that can reserve rows differ, on purpose, in what they do on a terminal reserved
rendering has not been qualified for. ``auto`` falls back to legacy rendering. ``reserved``
refuses to start, because a caller who asked for reserved rendering and silently got legacy
rendering has been given the behaviour they ruled out.
"""

from enum import StrEnum


class ToolbarMode(StrEnum):
    """How the bottom toolbar is rendered.

    A string enum rather than bare strings: this is the one place the set of modes is written
    down, and every comparison in the codebase is against a member rather than a spelling.
    Because the members *are* strings, ``bottom_toolbar_mode="reserved"`` keeps working and
    keeps comparing equal to :attr:`RESERVED`.
    """

    #: Disable the bottom toolbar (the default).
    OFF = "off"

    #: Use reserved rows where the terminal qualifies, and fall back silently where it does
    #: not. A backend that looks close enough is still a guess, and a wrong guess corrupts the
    #: screen the user is working in.
    AUTO = "auto"

    #: Require reserved rows, and refuse to start without them. A caller who asked for this
    #: and silently got legacy rendering has been given the behaviour they ruled out.
    RESERVED = "reserved"

    #: Redraw the toolbar with the prompt, as cmd2 always has.
    LEGACY = "legacy"


def _validate_toolbar_mode(mode: "ToolbarMode | str") -> ToolbarMode:
    """Check that a mode name is one cmd2 offers.

    :param mode: the requested mode, as a member or as its name
    :return: the corresponding member
    :raises ValueError: if the name is not a mode
    """
    try:
        return ToolbarMode(mode)
    except ValueError:
        offered = ", ".join(sorted(member.value for member in ToolbarMode))
        raise ValueError(f"{mode!r} is not a bottom toolbar mode; choose one of {offered}") from None
