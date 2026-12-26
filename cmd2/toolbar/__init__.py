"""Reserved rendering of the bottom toolbar.

Internal to cmd2: nothing here is public API, and nothing is exported from this package. Import
what is needed from the module which defines it.

The bottom rows of the terminal are taken out of its scroll region and painted on their own, while
prompt-toolkit and command output draw in the rows above. The modules, from the terminal upwards;
each imports only from those listed before it:

- ``scroll_region``: the escape sequences, as pure functions
- ``terminal_transaction``: the lock every write to the terminal is made under, and its guards
- ``output_recorder``: records the calls prompt-toolkit makes while it renders one frame
- ``managed_output``: writes command output to the terminal under the lock
- ``terminal_display``: the physical terminal, its geometry, and the reservation of its rows
- ``selection``: whether this terminal and this prompt-toolkit qualify for reserved rendering
- ``reserved_output``: the output prompt-toolkit renders through, which shows it the rows above
- ``toolbar_painter``: paints the reserved rows
- ``prompt_toolkit_bridge``: prepares, validates and commits prompt-toolkit's frames, and recovers
- ``reserved_toolbar``: one command loop's ownership of all of the above

``terminal_display`` and ``reserved_output`` are the one pair which need each other: the display
creates the adapter, and the adapter asks the display for the current geometry.

The rest of cmd2 uses this package from two places: ``cmd2.cmd2`` asks ``selection`` which
rendering to use and owns a ``ReservedToolbar`` for the life of a command loop, and
``cmd2.command_toolbar`` routes command output and its own display through it. In the other
direction the package takes these from the rest of cmd2: the public ``ToolbarMode`` and its
validation in ``selection``, and in ``reserved_toolbar`` the theme and the helper which stops the
process group for Ctrl-Z.
"""
