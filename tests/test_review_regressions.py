"""Regression tests for the 2026-06-13 review consensus fixes.

Each test pins one finding so the fix can't silently regress.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mailshepherd_mcp.actions import applescript, bulk, snapshot
from mailshepherd_mcp.actions.applescript import Place, Target
from mailshepherd_mcp.emlx import unsubscribe

# --- S2: _parse_result fails CLOSED on malformed osascript stdout -----------
_REVIEW = Place("U", "MCP-Trashed-2026-06-13")
_INBOX = Place("U", "INBOX")


def _chunk(*message_ids: str, source: Place = _INBOX) -> list[Target]:
    return [Target(i, m, source, _REVIEW) for i, m in enumerate(message_ids, 1)]


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "not-a-count-line\nFAIL:1\tx",
        "2|0\n",  # one message too many
        "0|0\n",  # one message unaccounted for
        "0|1\n",  # a failure without a name
        "0|1\nFAIL:99\tboom\n",  # not a message we asked for
        "0|1\nFAIL:x\tboom\n",
    ],
)
def test_parse_result_raises_when_the_answer_does_not_add_up(stdout: str) -> None:
    """The journal says "moved" for every message that isn't listed as failed,
    so an answer that leaves one out must not be believed."""
    with pytest.raises(applescript.AppleScriptError):
        applescript._parse_result(stdout, _chunk("a@x"))


def test_parse_result_keeps_the_error_text_per_message() -> None:
    a, b, c = chunk = _chunk("a@x", "b@x", "c@x")
    result = applescript._parse_result(
        "1|2\nFAIL:1\tCan't get message id 1.\nFAIL:3\tboom\nmore boom\n", chunk
    )
    assert (result.moved, result.failed, result.attempted) == (1, 2, 3)
    assert result.errors == {a: "Can't get message id 1.", c: "boom"}
    assert b not in result.errors


def test_batch_results_add_up() -> None:
    a, b = _chunk("a@x", "b@x")
    first = applescript.BatchResult(moved=2, attempted=3, errors={a: "x"})
    second = applescript.BatchResult(moved=0, attempted=1, errors={b: "y"})
    both = first.merge(second)
    assert (both.moved, both.failed, both.attempted) == (2, 2, 4)
    assert both.errors == {a: "x", b: "y"}


# --- S3: _looks_like_url restricts to http/https ---------------------------
@pytest.mark.parametrize(
    "uri",
    [
        "javascript://alert(1)",
        "file:///etc/passwd",
        "ftp://host/x",
        "data:text/html,evil",
        "relative/path",
        "",
    ],
)
def test_looks_like_url_rejects_non_http(uri: str) -> None:
    assert unsubscribe._looks_like_url(uri) is False


@pytest.mark.parametrize("uri", ["http://example.com/u", "https://example.com/u?t=1"])
def test_looks_like_url_accepts_http(uri: str) -> None:
    assert unsubscribe._looks_like_url(uri) is True


# --- A: a move whose post-move callback dies still leaves a recoverable row -
def test_prejournal_survives_callback_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If Mail moves the message but the callback after it raises, the
    message must NOT be lost. The ``pending`` row written before the move has
    the original location, so undo and sweep can still find it."""
    snapshot_db_path = tmp_path / "snapshots.db"
    chunk = _chunk("orphan@x.example")
    moved_scripts: list[str] = []

    def fake_run(script: str, **_kw: object) -> str:
        moved_scripts.append(script)
        return "1|0\n"  # move "succeeds"

    def exploding_complete(_c: object, _r: object) -> None:
        raise RuntimeError("snapshot DB write blew up after the move")

    monkeypatch.setattr(applescript, "run_osascript", fake_run)
    with pytest.raises(RuntimeError, match="blew up"):
        applescript.execute(
            chunk,
            on_chunk_start=lambda c: bulk._prejournal_chunk_rows(
                verdict="unsubscribe_and_purge",
                label=_REVIEW.mailbox,
                chunk=c,
                urls={1: "imap://U/INBOX"},
                snapshot_db_path=snapshot_db_path,
                row_ids={},
            ),
            on_chunk_complete=exploding_complete,
        )

    assert moved_scripts, "the move should have executed"
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        [row] = snapshot.snapshots_for_label(
            conn, _REVIEW.mailbox, status=("moved", "pending")
        )
    assert (row.original_mailbox_url, row.status) == ("imap://U/INBOX", "pending")


# --- Migration backfills dest_account on a v0 DB with old table ------
def test_open_snapshot_db_backfills_dest_account_on_legacy_v0_table(
    tmp_path: Path,
) -> None:
    """A DB sitting at ``user_version == 0`` that ALREADY has a
    pre-``dest_account`` ``snapshots`` table must still get the column
    backfilled. Pre-fix the ``current == 0`` branch only ran
    ``CREATE TABLE IF NOT EXISTS`` (a no-op against the existing table)
    and never reached the v1-only ALTER, leaving ``dest_account``
    permanently missing → every write crashes (review).
    """
    db_path = tmp_path / "snapshots.db"
    # Hand-craft a legacy table WITHOUT dest_account, left at version 0.
    raw = sqlite3.connect(db_path)
    try:
        raw.executescript(
            """
            CREATE TABLE snapshots (
                id INTEGER PRIMARY KEY,
                label TEXT NOT NULL,
                message_id TEXT NOT NULL,
                original_mailbox_url TEXT NOT NULL,
                original_account TEXT NOT NULL DEFAULT '',
                dest_mailbox TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'moved',
                reason TEXT NOT NULL DEFAULT '',
                moved_at TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO snapshots (label, message_id, original_mailbox_url)
            VALUES ('MCP-Trashed-2026-01-01', 'legacy@x.example', 'imap://U/INBOX');
            """
        )
        raw.commit()
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
        cols_before = {row[1] for row in raw.execute("PRAGMA table_info(snapshots)")}
        assert "dest_account" not in cols_before
    finally:
        raw.close()

    # Opening through the migration must add the column and bump to v2,
    # preserving the existing row.
    with snapshot.open_snapshot_db(db_path) as conn:
        cols_after = {
            row["name"] for row in conn.execute("PRAGMA table_info(snapshots)")
        }
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert "dest_account" in cols_after
    assert version == 2
    assert count == 1  # legacy row preserved


# ---------------------------------------------------------------------------
# Triple review 2026-07-07 - regression tests for the applied findings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "<a\x01b@evil.example>",  # control byte inside bracketed id
        "<tab\there@evil.example>",  # TAB inside bracketed id
        "bare\x1fid@evil.example",  # control byte in bare fallback
        "bare\tid@evil.example",  # TAB passes the old ' ' check
    ],
)
def test_extract_message_id_rejects_control_characters(raw: str) -> None:
    """Consensus #1: control bytes must fail closed in extraction.

    ``\\s`` does not match e.g. ``\\x01`` and the bare fallback only
    rejected literal spaces - such ids would crash ``_quote`` MID-RUN
    and strand pending snapshot rows.
    """
    assert bulk._extract_message_id(raw) == ""


def test_extract_message_id_still_accepts_normal_ids() -> None:
    assert bulk._extract_message_id("<ok@example.com>") == "ok@example.com"
    assert bulk._extract_message_id("bare@example.com") == "bare@example.com"


def _parsed(headers: dict[str, str], html_body: str = "") -> object:
    from mailshepherd_mcp.emlx.parser import ParsedEmlx

    return ParsedEmlx(path=Path("/dev/null"), headers=headers, html_body=html_body)


def test_one_click_requires_header_source() -> None:
    """Consensus #2: a body-scraped URL must NEVER be
    auto-POSTable, even when List-Unsubscribe-Post is present."""
    parsed = _parsed(
        {"list-unsubscribe-post": "List-Unsubscribe=One-Click"},
        html_body='<a href="https://evil.example/remove-me">unsubscribe</a>',
    )
    info = unsubscribe.extract_unsubscribe_info(parsed)
    assert info.source == "body"
    assert info.http_urls  # the link IS harvested for manual use...
    assert info.one_click is False  # ...but never one-click


def test_one_click_requires_https() -> None:
    """Consensus #2: RFC 8058 one-click requires https."""
    parsed = _parsed(
        {
            "list-unsubscribe": "<http://news.example/unsub/1>",
            "list-unsubscribe-post": "List-Unsubscribe=One-Click",
        }
    )
    info = unsubscribe.extract_unsubscribe_info(parsed)
    assert info.one_click is False


def test_one_click_granted_for_https_header_url() -> None:
    parsed = _parsed(
        {
            "list-unsubscribe": "<https://news.example/unsub/1>",
            "list-unsubscribe-post": "List-Unsubscribe=One-Click",
        }
    )
    info = unsubscribe.extract_unsubscribe_info(parsed)
    assert info.one_click is True


def test_scan_body_is_bounded_against_hostile_html() -> None:
    """Finding #6: the anchor scan must not run quadratic on unclosed
    anchors, and must not scan past _SCAN_BODY_MAX."""
    # A link hidden BEYOND the cap must not be harvested.
    padding = "x" * (unsubscribe._SCAN_BODY_MAX + 10)
    late_link = '<a href="https://late.example/unsubscribe">unsubscribe</a>'
    assert unsubscribe._scan_body_for_unsubscribe(padding + late_link) == []
    # A normal footer link inside the cap still works.
    body = "y" * 1000 + '<a href="https://ok.example/unsubscribe">unsubscribe</a>'
    assert unsubscribe._scan_body_for_unsubscribe(body) == [
        "https://ok.example/unsubscribe"
    ]


def test_prejournal_rejects_conflicting_dest_account(tmp_path: Path) -> None:
    """Finding #7: the label/dest-account guard is re-validated inside
    the pre-journal transaction - a row journaled by ANOTHER process
    between bulk_action's early check and the insert must abort the
    chunk BEFORE any AppleScript move."""
    db_path = tmp_path / "snapshots.db"
    label = "MCP-Trashed-2026-07-07"
    # Simulate the other process: journal a row under the same label
    # with a DIFFERENT dest_account.
    with snapshot.open_snapshot_db(db_path) as conn:
        snapshot.record_move(
            conn,
            label,
            "other@x",
            "imap://OTHER-UUID/INBOX",
            original_account="OTHER-UUID",
            dest_mailbox=label,
            dest_account="OTHER-UUID",
            status="pending",
            reason="test:pending",
        )

    mine = Target(1, "mine@x", Place("MY-UUID", "INBOX"), Place("MY-UUID", label))
    with pytest.raises(RuntimeError, match="concurrent writer"):
        bulk._prejournal_chunk_rows(
            verdict="unsubscribe_and_purge",
            label=label,
            chunk=[mine],
            urls={1: "imap://MY-UUID/INBOX"},
            snapshot_db_path=db_path,
            row_ids={},
        )
    # And nothing from OUR chunk was journaled.
    with snapshot.open_snapshot_db(db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE message_id = 'mine@x'"
        ).fetchone()[0]
    assert count == 0
