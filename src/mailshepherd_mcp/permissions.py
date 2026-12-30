"""Role-based permissions for the tool surface.

The server runs locally on behalf of one macOS user, so "roles" here are
capability profiles the *user* picks for the LLM client, not accounts.
Every tool carries exactly one permission tag; at startup the server
hides every tool whose permission is not granted, and each mutating tool
re-checks its permission at call time (defense in depth).

Permissions
-----------

``read``     Aggregates and headers from Mail's index and ``.emlx`` files.
             Never changes anything. Always granted.
``move``     ``bulk_action(apply=True)``: move mail into a dated
             ``MCP-Trashed-*`` review mailbox. Implies ``restore``.
``restore``  ``undo``: move a label's mail back to where it came from.
``dispose``  ``sweep_temp_folder``: send a cooled-off label to Trash.

Roles
-----

``reader``     read                         (default)
``organizer``  read, move, restore
``admin``      read, move, restore, dispose

Configuration (first match wins):

1. ``MAILSHEPHERD_MCP_PERMISSIONS`` - comma-separated permissions, e.g.
   ``read,move``. ``read`` is always added; ``move`` adds ``restore``.
2. ``MAILSHEPHERD_MCP_ROLE`` - one of the role names above.
3. Legacy ``APPLE_MAIL_MCP_LIVE=1`` (pre-RBAC opt-in) - maps to ``admin``
   so existing configs keep their behaviour.
4. Nothing set - ``reader``.

An unknown role or permission name raises :class:`PermissionConfigError`
instead of silently falling back, so a typo never grants or hides more
than the user intended.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum

from fastmcp.exceptions import ToolError

from . import env


class Permission(StrEnum):
    """One capability. The value doubles as the FastMCP tool tag."""

    READ = "read"
    MOVE = "move"
    RESTORE = "restore"
    DISPOSE = "dispose"


WRITE_PERMISSIONS: frozenset[Permission] = frozenset(
    {Permission.MOVE, Permission.RESTORE, Permission.DISPOSE}
)

ROLES: dict[str, frozenset[Permission]] = {
    "reader": frozenset({Permission.READ}),
    "organizer": frozenset({Permission.READ, Permission.MOVE, Permission.RESTORE}),
    "admin": frozenset(Permission),
}

DEFAULT_ROLE = "reader"

LEGACY_LIVE_ENV_VAR = "APPLE_MAIL_MCP_LIVE"
"""Pre-RBAC write opt-in. ``1``/``true``/``yes`` maps to ``admin``."""


class PermissionConfigError(ValueError):
    """``MAILSHEPHERD_MCP_ROLE`` / ``MAILSHEPHERD_MCP_PERMISSIONS`` is malformed."""


class PermissionDeniedError(ToolError):
    """A tool was called without the permission it needs.

    Subclasses :class:`fastmcp.exceptions.ToolError` so the message
    reaches the client verbatim even when error details are masked.
    """


@dataclass(frozen=True)
class Grant:
    """The resolved permission set and where it came from."""

    permissions: frozenset[Permission]
    role: str | None
    """Role name when the grant came from a role, else ``None``."""
    source: str
    """``MAILSHEPHERD_MCP_PERMISSIONS`` / ``MAILSHEPHERD_MCP_ROLE`` / legacy / default."""

    def allows(self, permission: Permission) -> bool:
        return permission in self.permissions

    @property
    def can_write(self) -> bool:
        return bool(self.permissions & WRITE_PERMISSIONS)

    def sorted_names(self) -> list[str]:
        order = list(Permission)
        return [p.value for p in sorted(self.permissions, key=order.index)]


def _normalise(perms: set[Permission]) -> frozenset[Permission]:
    perms.add(Permission.READ)
    if Permission.MOVE in perms:
        # Moving without being able to undo would strip the safety net.
        perms.add(Permission.RESTORE)
    return frozenset(perms)


def _parse_permissions(raw: str) -> frozenset[Permission]:
    perms: set[Permission] = set()
    for token in raw.split(","):
        name = token.strip().lower()
        if not name:
            continue
        try:
            perms.add(Permission(name))
        except ValueError:
            valid = ", ".join(p.value for p in Permission)
            raise PermissionConfigError(
                f"Unknown permission {name!r} in MAILSHEPHERD_MCP_PERMISSIONS. "
                f"Valid: {valid}."
            ) from None
    return _normalise(perms)


def resolve() -> Grant:
    """Resolve the current grant from the environment.

    Cheap; called at startup for tool visibility and again by every
    mutating call, so a changed environment never widens access silently.
    """
    raw_perms = env.get("PERMISSIONS")
    if raw_perms:
        return Grant(
            _parse_permissions(raw_perms), None, "MAILSHEPHERD_MCP_PERMISSIONS"
        )

    raw_role = env.get("ROLE").lower()
    if raw_role:
        if raw_role not in ROLES:
            valid = ", ".join(ROLES)
            raise PermissionConfigError(
                f"Unknown role {raw_role!r} in MAILSHEPHERD_MCP_ROLE. Valid: {valid}."
            )
        return Grant(ROLES[raw_role], raw_role, "MAILSHEPHERD_MCP_ROLE")

    legacy = os.environ.get(LEGACY_LIVE_ENV_VAR, "").strip().lower()
    if legacy in {"1", "true", "yes"}:
        return Grant(ROLES["admin"], "admin", LEGACY_LIVE_ENV_VAR)

    return Grant(ROLES[DEFAULT_ROLE], DEFAULT_ROLE, "default")


def require(permission: Permission) -> Grant:
    """Raise :class:`PermissionDeniedError` unless ``permission`` is granted."""
    grant = resolve()
    if not grant.allows(permission):
        have = ", ".join(grant.sorted_names())
        raise PermissionDeniedError(
            f"Permission {permission.value!r} is not granted (current: {have}). "
            f"Ask the user to set MAILSHEPHERD_MCP_ROLE (organizer/admin) or "
            f"MAILSHEPHERD_MCP_PERMISSIONS in the MCP server config and restart it."
        )
    return grant


def hidden_tags(grant: Grant) -> set[str]:
    """Tool tags to disable so ungranted tools never reach the client."""
    return {p.value for p in Permission if not grant.allows(p)}
