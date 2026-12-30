"""Server wiring: missing Full Disk Access explains itself instead of
killing the server, and the CLI answers --version without serving."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import mailshepherd_mcp
from mailshepherd_mcp.config import FullDiskAccessError
from mailshepherd_mcp.db import envelope
from mailshepherd_mcp.server import FDA_HELP, build_server, check_mail_access


@pytest.fixture
def no_fda(monkeypatch: pytest.MonkeyPatch) -> None:
    def _denied():
        raise FullDiskAccessError("Cannot read ~/Library/Mail")

    monkeypatch.setattr(envelope, "find_mail_dir", _denied)


def test_check_mail_access_reports_missing_fda(no_fda: None) -> None:
    assert check_mail_access() == FDA_HELP


def test_fda_help_offers_the_mail_folder_only() -> None:
    """macOS 27.3 can grant one folder; never ask for more than we need."""
    assert "macOS 27.3" in FDA_HELP
    assert "~/Library/Mail" in FDA_HELP


def test_read_tool_returns_fda_explanation(no_fda: None) -> None:
    server = build_server()

    async def _call() -> None:
        async with Client(server) as client:
            await client.call_tool("triage_table", {})

    with pytest.raises(ToolError, match="Full Disk Access"):
        asyncio.run(_call())


def test_ping_reports_status_without_fda(no_fda: None) -> None:
    server = build_server()

    async def _call() -> dict:
        async with Client(server) as client:
            return (await client.call_tool("ping", {})).structured_content

    data = asyncio.run(_call())
    assert data["ok"] is False
    assert data["mail_access"] == FDA_HELP
    assert data["role"] == "reader"
    assert data["permissions"] == ["read"]


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        mailshepherd_mcp.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == mailshepherd_mcp.__version__
