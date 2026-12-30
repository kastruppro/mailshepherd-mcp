"""Shared tool metadata: permission tags and MCP annotation presets.

Every tool is registered with exactly one permission tag from
:class:`mailshepherd_mcp.permissions.Permission` (the server hides tools whose
permission is not granted) plus annotations clients use to decide when
to ask the user for confirmation.
"""

from __future__ import annotations

from mcp.types import ToolAnnotations

from ..permissions import Permission

READ_ONLY = ToolAnnotations(
    read_only_hint=True, idempotent_hint=True, open_world_hint=False
)
"""Reads Mail's index / ``.emlx`` files; never changes anything."""

MOVES_MAIL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)
"""Moves the user's mail. Reversible via ``undo``, but still a change the
client should confirm."""

RESTORES_MAIL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
"""Moves mail back to where it came from; a repeat call is a no-op."""

DISPOSES_MAIL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)
"""Sends a label to Trash and ends ``undo`` for it."""


def tags_for(permission: Permission) -> set[str]:
    return {permission.value}
