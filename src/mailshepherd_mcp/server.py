"""FastMCP server instance, tool registration and permission wiring.

Tool implementations live in ``mailshepherd_mcp.tools.*``; this module stays a
thin registry. Every tool carries one permission tag (see
:mod:`mailshepherd_mcp.permissions`); :func:`apply_permissions` hides the
tools whose permission the user has not granted.
"""

from __future__ import annotations

import logging
import platform
import sqlite3

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from typing_extensions import TypedDict

from . import __version__, permissions
from .config import FDA_HELP, FullDiskAccessError
from .db.envelope import EnvelopeSchemaError, probe_access
from .permissions import Grant, Permission
from .tools import actions, basics, triage, unsubscribe
from .tools._meta import READ_ONLY, tags_for

logger = logging.getLogger(__name__)

SERVER_NAME = "mailshepherd-mcp"


class MailAccessMiddleware(Middleware):
    """Turn mail-access failures into one actionable tool error.

    The server starts even without Full Disk Access (so the client can show
    a useful message instead of "server disconnected"); every tool that
    then hits the protected Mail directory returns this explanation rather
    than an empty result that would mislead the model.
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next):  # type: ignore[override]
        try:
            return await call_next(context)
        except Exception as exc:
            # FastMCP wraps tool exceptions in a ToolError; look at the
            # whole cause chain for the mail-access failures we explain.
            cause: BaseException | None = exc
            while cause is not None:
                if isinstance(cause, FullDiskAccessError):
                    raise ToolError(FDA_HELP) from exc
                if isinstance(cause, EnvelopeSchemaError):
                    raise ToolError(
                        "Apple Mail's index has an unexpected schema, probably "
                        "after a macOS update. Please report this with the "
                        f"details: {cause}"
                    ) from exc
                cause = cause.__cause__
            raise


INSTRUCTIONS = (
    "MCP server for Apple Mail on macOS. It reads Mail's own index, so "
    "answers come back as compact aggregates (sender rows, counts, "
    "samples, URLs) - never full message bodies. "
    "Explore with list_accounts(), list_mailboxes(), triage_table() "
    "(top senders), analyze_sender(), find_buried_important() and "
    "protect_list() (mail that must not be touched), "
    "find_recurring_charges() (subscriptions), "
    "extract_unsubscribe_links() and propose_policy() (a 4-bucket "
    "recommendation per sender). "
    "Write tools only appear when the user granted them: bulk_action() "
    "previews by default and with apply=True moves mail into a dated "
    "MCP-Trashed-YYYY-MM-DD review mailbox; undo(label) moves it back; "
    "sweep_temp_folder(label) sends a label to Trash after a 7-day "
    "cooling period. Nothing is ever deleted in the same call as a move. "
    "Always show the user a preview and get explicit confirmation before "
    "any apply=True, undo or sweep. When a tool can't move something, stop "
    "and tell the user; never go around it with AppleScript or a shell, not "
    "even to count. That skips the receipt guard and the undo journal. "
    "ping() reports the active "
    "permissions and whether Mail's data is readable."
)


class PingResult(TypedDict):
    """Response from ``ping``."""

    ok: bool
    server: str
    version: str
    platform: str
    python: str
    role: str | None
    permissions: list[str]
    mail_access: str
    """``"ok"`` or a human-readable reason Mail's data is unreadable."""


def check_mail_access() -> str:
    """``"ok"`` when the Envelope Index opens with the expected schema,
    else a one-line explanation (FDA missing, schema drift, ...)."""
    try:
        probe_access()
    except FullDiskAccessError:
        return FDA_HELP
    except EnvelopeSchemaError as exc:
        return f"Unexpected Envelope Index schema: {exc}"
    except (sqlite3.Error, OSError) as exc:
        return f"Cannot open Apple Mail's index: {exc}"
    return "ok"


def build_server() -> FastMCP:
    """Create a server with every tool registered (nothing hidden yet)."""
    server = FastMCP(
        name=SERVER_NAME,
        version=__version__,
        website_url="https://github.com/kastruppro/mailshepherd-mcp",
        middleware=[MailAccessMiddleware()],
        instructions=INSTRUCTIONS,
    )
    # Each group attaches its tools next to its own domain logic.
    basics.register(server)
    triage.register(server)
    unsubscribe.register(server)
    actions.register(server)

    @server.tool(
        title="Health check",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def ping() -> PingResult:
        """Health check: server version, active permissions, Mail data access.

        Call this first when tools fail or seem to be missing: it shows which
        permissions the user granted (write tools are hidden without them) and
        whether macOS lets the server read Mail's data.

        Returns:
            Server/runtime info, the resolved role and permissions, and
            ``mail_access`` (``"ok"`` or what is wrong).

        Example:
            >>> ping()
            {"ok": true, "server": "mailshepherd-mcp", "version": "0.2.0",
             "role": "reader", "permissions": ["read"], "mail_access": "ok", ...}
        """
        grant = permissions.resolve()
        access = check_mail_access()
        return {
            "ok": access == "ok",
            "server": SERVER_NAME,
            "version": __version__,
            "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "python": platform.python_version(),
            "role": grant.role,
            "permissions": grant.sorted_names(),
            "mail_access": access,
        }

    return server


mcp: FastMCP = build_server()
"""Module-level instance for ``fastmcp`` tooling and the console script."""


def apply_permissions(server: FastMCP, grant: Grant) -> None:
    """Hide every tool whose permission tag is not in ``grant``."""
    hidden = permissions.hidden_tags(grant)
    if hidden:
        server.disable(tags=hidden)
    logger.info(
        "mailshepherd-mcp %s: role=%s permissions=%s (from %s)",
        __version__,
        grant.role or "custom",
        ",".join(grant.sorted_names()),
        grant.source,
    )


def run() -> None:
    """Resolve permissions, check Mail access, then serve over stdio.

    A malformed permission config raises (fail loud: never guess at what
    the user meant to grant). Missing Full Disk Access only logs a warning:
    the server still starts and every affected tool explains the fix.
    """
    grant = permissions.resolve()
    apply_permissions(mcp, grant)
    access = check_mail_access()
    if access != "ok":
        logger.warning("Startup check: %s", access)
    # No banner: it also triggers FastMCP's PyPI update check, and a local
    # mail server should make no network calls of its own.
    mcp.run(show_banner=False)
