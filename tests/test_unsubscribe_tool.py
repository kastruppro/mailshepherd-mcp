"""Integration tests for the unsubscribe / propose_policy MCP tools.

These tests exercise the tool wrappers end-to-end with:

* the in-memory ``envelope_db`` fixture (Envelope Index),
* a synthetic ``Mail/V*``-shaped directory tree on disk seeded with
  one ``.emlx`` per message ROWID,
* the tool wrappers, called as plain Python functions through the
  ``FastMCP`` registry.

We don't spin up the MCP transport - registering against a stub MCP and
invoking the registered callables directly is enough to validate the
integration.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mailshepherd_mcp.db import envelope as envelope_mod
from mailshepherd_mcp.emlx.locator import clear_cache
from mailshepherd_mcp.tools import unsubscribe as unsubscribe_tool


@pytest.fixture
def mail_tree(envelope_db: Path, tmp_path: Path) -> Path:
    """Materialise a tmp Mail/V99 tree mirroring ``envelope_db``'s rows.

    Each message ROWID in the fixture gets a synthetic ``.emlx`` file
    under the right account/mailbox path. The List-Unsubscribe headers
    are seeded per-sender so the tool returns distinguishable results.
    """
    mail_root = tmp_path / "MailV99"
    mail_root.mkdir(parents=True, exist_ok=True)

    # Map sender address → MIME headers we want in their .emlx files.
    sender_headers: dict[str, str] = {
        "noreply@bulky.example": (
            "Subject: bulky news\n"
            "List-Unsubscribe: <mailto:unsub@bulky.example>, "
            "<https://bulky.example/u/abc>\n"
            "List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
            "List-ID: <weekly.bulky.example>\n"
            "Precedence: bulk\n"
        ),
        "marketing@news.bilka.example": (
            "Subject: ugens tilbud\n"
            "List-Unsubscribe: <https://bilka.example/unsub/xyz>\n"
            "Precedence: bulk\n"
        ),
        "noreply@bilka.example": (
            # Receipts sender - no unsubscribe header.
            "Subject: Receipt\n"
        ),
        "elgiganten@email.example": (
            # Mixed-stream sender with a one-click header.
            "Subject: marketing\n"
            "List-Unsubscribe: <https://elgi.example/unsub>\n"
            "List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
            "Precedence: bulk\n"
        ),
        "boss@work.example": (
            # Pure personal - no headers at all.
            "Subject: Status\n"
        ),
    }

    conn = sqlite3.connect(envelope_db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT m.ROWID AS rowid, mb.url AS url, a.address AS addr
        FROM messages m
        JOIN addresses a ON a.ROWID = m.sender
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        WHERE m.deleted = 0
        """
    ).fetchall()
    conn.close()

    for r in rows:
        url = r["url"]
        # imap://AAAA-BBBB-CCCC/INBOX → ("AAAA-BBBB-CCCC", "INBOX")
        from urllib.parse import urlparse

        parsed = urlparse(url)
        acct = parsed.netloc
        mbox = parsed.path.lstrip("/")
        sender = (r["addr"] or "").lower()
        headers = sender_headers.get(sender, "Subject: noise\n")
        mime = headers + "\nbody\n"
        mime_b = mime.encode()
        emlx_path = (
            mail_root
            / acct
            / f"{mbox}.mbox"
            / "INTERNAL"
            / "Data"
            / "1"
            / "2"
            / "Messages"
            / f"{r['rowid']}.emlx"
        )
        emlx_path.parent.mkdir(parents=True, exist_ok=True)
        emlx_path.write_bytes(f"{len(mime_b)}\n".encode() + mime_b)

    return mail_root


@pytest.fixture
def stub_mcp(envelope_db: Path, mail_tree: Path, monkeypatch: pytest.MonkeyPatch):
    """Register the unsubscribe tools against a fresh FastMCP + capture them.

    Patches ``db.envelope.find_mail_dir`` so ``connect()`` uses the
    fixture DB, then registers the tools with ``mail_root=mail_tree`` so
    the locator looks under our synthetic tree. Returns a dict mapping
    tool name → callable (the original function under
    ``mcp.tool``-decorated wrappers).
    """
    clear_cache()

    # Patch connect() to point at the fixture DB.
    real_connect = envelope_mod.connect

    from contextlib import contextmanager

    @contextmanager
    def fake_connect(db_path: Path | None = None):
        with real_connect(envelope_db) as conn:
            yield conn

    monkeypatch.setattr(envelope_mod, "connect", fake_connect)
    # Also patch the re-export used by the tool layer.
    import mailshepherd_mcp.db as db_pkg
    import mailshepherd_mcp.tools.unsubscribe as tools_unsub

    monkeypatch.setattr(db_pkg, "connect", fake_connect)
    monkeypatch.setattr(tools_unsub, "connect", fake_connect)

    captured: dict[str, Callable[..., Any]] = {}

    class _StubMCP:
        def tool(self, fn=None, **_kw):
            if fn is None:
                return self.tool
            captured[fn.__name__] = fn
            return fn

    stub = _StubMCP()
    unsubscribe_tool.register(stub, mail_root=mail_tree)  # type: ignore[arg-type]
    return captured


# ---------------------------------------------------------------------------
# extract_unsubscribe_links
# ---------------------------------------------------------------------------


def test_extract_unsubscribe_links_returns_one_click(stub_mcp) -> None:
    result = stub_mcp["extract_unsubscribe_links"]("noreply@bulky.example")
    assert result["samples_succeeded"] >= 1
    assert result["source"] == "header"
    assert result["one_click"] is True
    assert any(u.startswith("https://bulky.example/") for u in result["http_urls"])
    assert result["mailto"] == "mailto:unsub@bulky.example"
    assert result["precedence"] == "bulk"
    assert result["list_id"] == "weekly.bulky.example"


def test_extract_unsubscribe_links_empty_for_unknown_sender(stub_mcp) -> None:
    result = stub_mcp["extract_unsubscribe_links"]("ghost@nowhere.example")
    assert result["samples_checked"] == 0
    assert result["source"] == "none"
    assert result["http_urls"] == []


def test_extract_unsubscribe_links_no_header_returns_none_source(
    stub_mcp,
) -> None:
    """boss has no unsubscribe header anywhere → source 'none'."""
    result = stub_mcp["extract_unsubscribe_links"]("boss@work.example")
    assert result["source"] == "none"
    assert result["http_urls"] == []


# ---------------------------------------------------------------------------
# propose_policy
# ---------------------------------------------------------------------------


def test_propose_policy_protects_replied_sender(stub_mcp) -> None:
    """boss received a reply within the last day → protect/replied_recent."""
    p = stub_mcp["propose_policy"]("boss@work.example")
    assert p is not None
    assert p["verdict"] == "protect"
    assert "replied_recent" in p["reasons"]


def test_propose_policy_routes_pure_newsletter_to_unsub(stub_mcp) -> None:
    """50 messages, one-click unsubscribe, no protect signals."""
    p = stub_mcp["propose_policy"]("noreply@bulky.example")
    assert p is not None
    assert p["verdict"] == "unsubscribe_and_purge"
    assert "has_one_click_unsubscribe" in p["reasons"]
    assert p["unsubscribe"]["one_click"] is True


def test_propose_policy_keeps_mixed_stream_subscribed(stub_mcp) -> None:
    """elgiganten sends 20 marketing + 1 ordrebekræftelse → mixed stream."""
    p = stub_mcp["propose_policy"]("elgiganten@email.example")
    assert p is not None
    assert p["verdict"] == "keep_subscribed_auto_dispose"
    assert "has_transactional" in p["reasons"]


def test_propose_policy_returns_none_for_unknown(stub_mcp) -> None:
    p = stub_mcp["propose_policy"]("ghost@nowhere.example")
    assert p is None
