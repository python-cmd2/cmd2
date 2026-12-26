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

#: The most rows which reserved rendering can keep for the toolbar
_MAX_RESERVED_LINES = 3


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

    :param mode: the requested mode, as a member or as its lowercase name
    :return: the corresponding member
    :raises ValueError: if the name is not a mode
    """
    try:
        return ToolbarMode(mode)
    except ValueError:
        offered = ", ".join(sorted(member.value for member in ToolbarMode))
        raise ValueError(f"{mode!r} is not a bottom toolbar mode; choose one of {offered}") from None


def _validate_reserved_lines(lines: int) -> int:
    """Check that a number of toolbar lines is one cmd2 offers.

    :param lines: the requested number of lines
    :return: the same number
    :raises TypeError: if it is not an integer. A ``bool`` does not count as one.
    :raises ValueError: if it is out of range
    """
    if isinstance(lines, bool) or not isinstance(lines, int):
        raise TypeError(f"bottom_toolbar_reserved_lines must be an integer, not {lines!r}")
    if not 0 <= lines <= _MAX_RESERVED_LINES:
        raise ValueError(f"bottom_toolbar_reserved_lines must be from 0 to {_MAX_RESERVED_LINES}, not {lines}")
    return lines
