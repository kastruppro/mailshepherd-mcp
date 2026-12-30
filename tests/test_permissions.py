"""Role-based permissions: grant resolution and per-role tool visibility."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client

from mailshepherd_mcp import permissions
from mailshepherd_mcp.permissions import Permission, PermissionConfigError
from mailshepherd_mcp.server import apply_permissions, build_server

READ_TOOLS = {
    "ping",
    "list_accounts",
    "list_mailboxes",
    "triage_table",
    "find_buried_important",
    "protect_list",
    "analyze_sender",
    "compare_addresses_by_domain",
    "find_recurring_charges",
    "extract_unsubscribe_links",
    "propose_policy",
    "list_snapshots",
}


def _visible_tools() -> dict[str, object]:
    server = build_server()
    apply_permissions(server, permissions.resolve())

    async def _list() -> dict[str, object]:
        async with Client(server) as client:
            return {t.name: t for t in await client.list_tools()}

    return asyncio.run(_list())


def test_default_is_reader() -> None:
    grant = permissions.resolve()
    assert grant.role == "reader"
    assert grant.sorted_names() == ["read"]
    assert grant.source == "default"
    assert not grant.can_write


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("reader", ["read"]),
        ("organizer", ["read", "move", "restore"]),
        ("admin", ["read", "move", "restore", "dispose"]),
        ("ADMIN", ["read", "move", "restore", "dispose"]),
    ],
)
def test_roles(monkeypatch: pytest.MonkeyPatch, role: str, expected: list[str]) -> None:
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", role)
    assert permissions.resolve().sorted_names() == expected


def test_explicit_permissions_override_role_and_imply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", "admin")
    monkeypatch.setenv("MAILSHEPHERD_MCP_PERMISSIONS", " move ")
    grant = permissions.resolve()
    # read is always granted; move brings restore along (undo safety net).
    assert grant.sorted_names() == ["read", "move", "restore"]
    assert grant.role is None
    assert grant.source == "MAILSHEPHERD_MCP_PERMISSIONS"


def test_dispose_alone_does_not_grant_move(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAILSHEPHERD_MCP_PERMISSIONS", "dispose")
    assert permissions.resolve().sorted_names() == ["read", "dispose"]


def test_unknown_role_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", "superuser")
    with pytest.raises(PermissionConfigError, match="superuser"):
        permissions.resolve()


def test_unknown_permission_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAILSHEPHERD_MCP_PERMISSIONS", "read,delete")
    with pytest.raises(PermissionConfigError, match="delete"):
        permissions.resolve()


def test_legacy_names_still_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPLE_MAIL_MCP_ROLE", "organizer")
    assert permissions.resolve().role == "organizer"
    monkeypatch.delenv("APPLE_MAIL_MCP_ROLE")
    monkeypatch.setenv("APPLE_MAIL_MCP_LIVE", "1")
    assert permissions.resolve().role == "admin"


def test_new_role_beats_legacy_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPLE_MAIL_MCP_LIVE", "1")
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", "reader")
    assert permissions.resolve().role == "reader"


def test_require_raises_tool_error_with_remediation() -> None:
    with pytest.raises(
        permissions.PermissionDeniedError, match="MAILSHEPHERD_MCP_ROLE"
    ):
        permissions.require(Permission.DISPOSE)


def test_reader_sees_only_read_tools() -> None:
    assert set(_visible_tools()) == READ_TOOLS


def test_organizer_sees_move_and_undo_but_not_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", "organizer")
    assert set(_visible_tools()) == READ_TOOLS | {"bulk_action", "undo"}


def test_admin_sees_everything_with_annotations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", "admin")
    tools = _visible_tools()
    assert set(tools) == READ_TOOLS | {"bulk_action", "undo", "sweep_temp_folder"}
    for name, tool in tools.items():
        assert tool.title, name  # some clients drop untitled tools
        ann = tool.annotations
        assert ann is not None, name
        if name in READ_TOOLS:
            assert ann.read_only_hint is True, name
        else:
            assert ann.read_only_hint is False, name
    assert tools["bulk_action"].annotations.destructive_hint is True
    assert tools["sweep_temp_folder"].annotations.destructive_hint is True
    assert tools["undo"].annotations.destructive_hint is False
    # Python attributes are snake_case; the wire format clients read must
    # keep the protocol's camelCase names.
    wire = tools["bulk_action"].annotations.model_dump(by_alias=True)
    assert wire["readOnlyHint"] is False
    assert wire["destructiveHint"] is True


def test_bulk_preview_allowed_but_apply_denied_without_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defense in depth: even if a client calls a hidden tool directly,
    the call-time check refuses the write."""
    from mailshepherd_mcp.tools import actions as actions_tool

    captured: dict[str, object] = {}

    class _StubMCP:
        def tool(self, fn=None, **_kw):
            if fn is None:
                return self.tool
            captured[fn.__name__] = fn
            return fn

    actions_tool.register(_StubMCP())  # type: ignore[arg-type]
    with pytest.raises(permissions.PermissionDeniedError):
        asyncio.run(captured["bulk_action"]("protect", "a@x.example", apply=True))
    with pytest.raises(permissions.PermissionDeniedError):
        asyncio.run(captured["undo"]("MCP-Trashed-2026-01-01"))
