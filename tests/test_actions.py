"""Tests for the ``actions/`` write layer + ``tools/actions`` MCP wrappers.

Subprocess invocation is mocked everywhere. The only tests that
intentionally let the live-mode gate fire are the two that *verify* the
gate refuses to run when the env var is unset - they still don't reach a
real ``osascript`` because we monkeypatch :mod:`subprocess.run`.

``fake_mail`` replaces ``actions.applescript.run_osascript`` with a Mail that
acts on the script: it moves the messages in the fixture index, and refuses
what the real Mail refuses.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mailshepherd_mcp.actions import _lock, applescript, bulk, labels, snapshot
from mailshepherd_mcp.actions.applescript import Place, Target
from mailshepherd_mcp.classify.patterns import is_protected_subject
from mailshepherd_mcp.config import FullDiskAccessError
from mailshepherd_mcp.db import envelope as envelope_mod
from mailshepherd_mcp.emlx.locator import clear_cache
from mailshepherd_mcp.tools import actions as actions_tool

from .fake_mail import FakeMail, index_message_ids


def _run(coro_or_value):
    """Await ``coro_or_value`` if it's a coroutine; return as-is otherwise.

    The mutation tool wrappers (Task 9) are ``async def``. Existing
    sync tests that call ``stub_actions["bulk_action"](...)`` etc.
    receive coroutines instead of dicts. Wrap calls in ``_run(...)``
    so the test code doesn't need ``await`` syntax.
    """
    import asyncio
    import inspect

    if inspect.iscoroutine(coro_or_value):
        return asyncio.run(coro_or_value)
    return coro_or_value


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mail_tree(envelope_db: Path, tmp_path: Path) -> Path:
    """Synthetic ``Mail/V99`` directory tree, one ``.emlx`` per ROWID.

    Every ``.emlx`` carries a unique ``Message-ID`` header derived from
    the ROWID so the bulk pipeline can resolve real RFC 5322 ids.
    """
    mail_root = tmp_path / "MailV99"
    mail_root.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(envelope_db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT m.ROWID AS rowid, mb.url AS url
        FROM messages m
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        WHERE m.deleted = 0
        """
    ).fetchall()
    conn.close()

    from urllib.parse import urlparse

    for r in rows:
        parsed = urlparse(r["url"])
        acct = parsed.netloc
        mbox = parsed.path.lstrip("/")
        mime = (
            f"Message-ID: <rowid-{r['rowid']}@fixture.example>\nSubject: stub\n\nbody\n"
        )
        mime_b = mime.encode()
        emlx = (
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
        emlx.parent.mkdir(parents=True, exist_ok=True)
        emlx.write_bytes(f"{len(mime_b)}\n".encode() + mime_b)

    return mail_root


@pytest.fixture
def snapshot_db_path(tmp_path: Path) -> Path:
    """Empty snapshot DB path in tmp_path."""
    return tmp_path / "snapshots.db"


@pytest.fixture
def fake_connect(envelope_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``bulk_action`` at the fixture instead of the real index."""
    real_connect = envelope_mod.connect

    @contextmanager
    def _fake(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
        with real_connect(envelope_db) as conn:
            yield conn

    monkeypatch.setattr(bulk, "connect", _fake)


@pytest.fixture
def stub_actions(
    envelope_db: Path,
    mail_tree: Path,
    snapshot_db_path: Path,
    fake_connect: None,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Callable[..., Any]]:
    """Register tools/actions against a stub FastMCP and return the callables."""
    clear_cache()

    captured: dict[str, Callable[..., Any]] = {}

    class _StubMCP:
        def tool(
            self, fn: Callable[..., Any] | None = None, **_kw: Any
        ) -> Callable[..., Any]:
            if fn is None:
                return self.tool
            captured[fn.__name__] = fn
            return fn

    actions_tool.register(
        _StubMCP(),  # type: ignore[arg-type]
        snapshot_db_path=snapshot_db_path,
        mail_root=mail_tree,
    )
    return captured


@pytest.fixture
def live_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grant every write permission (``admin`` role) for the test."""
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", "admin")


@pytest.fixture
def fake_mail(envelope_db: Path, monkeypatch: pytest.MonkeyPatch) -> FakeMail:
    """Mail, acted out on the fixture index. See :mod:`tests.fake_mail`."""
    index_message_ids(envelope_db)
    mail = FakeMail(envelope_db)
    monkeypatch.setattr(applescript, "run_osascript", mail.run)
    return mail


@pytest.fixture
def mock_osascript(fake_mail: FakeMail) -> list[str]:
    """The scripts :func:`fake_mail` got, in order."""
    return fake_mail.scripts


# ---------------------------------------------------------------------------
# Renderers - pure functions
# ---------------------------------------------------------------------------


def _targets(count: int) -> list[Target]:
    """``count`` messages on their way from the inbox to a review mailbox."""
    inbox, review = Place("U", "INBOX"), Place("U", "MCP-Trashed-2026-06-10")
    return [Target(i, f"id{i}@x", inbox, review) for i in range(1, count + 1)]


def _say_moved(script: str, **_kw: object) -> str:
    """Mail's answer when every message in ``script`` was moved."""
    count = len(re.findall(r"\{\d+, ", script))
    return f"{count}|0\n"


def test_render_script_escapes_quotes() -> None:
    """Embedded ``"`` and ``\\`` are escaped - script stays parseable."""
    script = applescript.render_script(
        [Target(7, 'weird"id\\@example.com', Place("", "INBOX"), Place("", 'Say "X"'))]
    )
    assert '{7, "weird\\"id\\\\@example.com"}' in script
    assert 'mailbox "Say \\"X\\""' in script


def test_render_script_resolves_each_pair_of_mailboxes_once() -> None:
    """Messages that go the same way share one block, whatever the order."""
    inbox, archive = Place("UUID-A", "INBOX"), Place("UUID-A", "Archive")
    review = Place("UUID-A", "MCP-Trashed-2026-06-10")
    script = applescript.render_script(
        [
            Target(1, "a@x", inbox, review),
            Target(2, "b@x", archive, review),
            Target(3, "c@x", inbox, review),
        ]
    )
    assert script.count('set srcMbox to mailbox "INBOX" of srcAcct') == 1
    assert script.count('set srcMbox to mailbox "Archive" of srcAcct') == 1
    assert '{{1, "a@x"}, {3, "c@x"}}' in script
    assert '{{2, "b@x"}}' in script


@pytest.mark.parametrize("dest", [Place("U", "INBOX"), None])
def test_scripts_look_up_by_number_and_never_search(dest: Place | None) -> None:
    """Mail refuses ``whose message id is in {...}`` (error -1700), and a
    search for one id did not answer in 45 seconds on 24,000 messages. The
    number takes 0.2 seconds in any mailbox."""
    script = applescript.render_script(
        [Target(5, "a@x", Place("U", "MCP-Trashed-2026-06-10"), dest)]
    )
    assert "«class mssg» id msgNo of srcMbox" in script
    assert "whose" not in script
    assert "mailboxes of" not in script


@pytest.mark.parametrize("dest", [Place("U", "INBOX"), None])
def test_scripts_check_the_message_id_before_they_act(dest: Place | None) -> None:
    """The number comes from the index, and the index can be behind."""
    script = applescript.render_script(
        [Target(5, "a@x", Place("U", "MCP-Trashed-2026-06-10"), dest)]
    )
    check = script.index("if (message id of msg) is not msgId then error")
    act = script.index("move msg to destMbox" if dest else "delete msg")
    assert check < act


def test_render_script_top_level_skips_account_lookup() -> None:
    """Empty account = top-level / "On My Mac" - no account binding."""
    script = applescript.render_script(
        [Target(1, "a@x", Place("", "Local-Folder"), Place("", "MCP-Trashed-X"))]
    )
    assert 'set srcMbox to mailbox "Local-Folder"\n' in script
    assert 'set destMbox to mailbox "MCP-Trashed-X"\n' in script
    assert "accounts" not in script


@pytest.mark.parametrize("mailbox", ["INBOX", "Archive", "Folders/Private", "Trash"])
def test_only_a_review_mailbox_can_be_emptied(mailbox: str) -> None:
    """A target without a destination goes to Trash. Whatever bug builds one
    for a real mailbox must stop here."""
    with pytest.raises(ValueError, match="not a review mailbox"):
        applescript.render_script([Target(1, "a@x", Place("U", mailbox), None)])


# Golden snapshots pinning the EXACT rendered AppleScript. The tests above
# check individual properties; these pin every byte so any accidental drift is
# caught immediately. Regenerate tests/golden_scripts/ if a change is
# intentional - and review the diff line by line: only a live test shows
# whether Mail accepts a new form.
_GOLDEN_DIR = Path(__file__).parent / "golden_scripts"
_REVIEW = Place("ACCT-9", "MCP-Trashed-2026-06-10")
_GOLDEN_CASES = {
    "move_grouped.applescript": [
        Target(1, "a@x", Place("ACCT-1", "INBOX"), _REVIEW),
        Target(2, "b@x", Place("ACCT-1", "INBOX"), _REVIEW),
        Target(3, "c@x", Place("", "Work/Projects"), _REVIEW),
        Target(4, "d@x", Place("ACCT-2", "Archive"), _REVIEW),
    ],
    "move_local.applescript": [
        Target(1, "a@x", Place("", "INBOX"), Place("", "MCP-Trashed-2026-06-10"))
    ],
    "undo_grouped.applescript": [
        Target(1, "a@x", _REVIEW, Place("ACCT-1", "INBOX")),
        Target(2, "b@x", _REVIEW, Place("ACCT-1", "INBOX")),
        Target(3, "c@x", _REVIEW, Place("", "Work/Projects")),
    ],
    "permanent_delete.applescript": [
        Target(1, "a@x", _REVIEW, None),
        Target(2, "b@x", _REVIEW, None),
    ],
}


@pytest.mark.parametrize("name", sorted(_GOLDEN_CASES))
def test_render_scripts_match_golden(name: str) -> None:
    """Rendered AppleScript must match its golden file byte-for-byte."""
    expected = (_GOLDEN_DIR / name).read_text()
    actual = applescript.render_script(_GOLDEN_CASES[name])
    assert actual == expected, (
        f"{name} drifted from its golden snapshot. If intentional, "
        f"regenerate tests/golden_scripts/{name} and review the diff."
    )


def test_scripts_address_mail_by_bundle_id() -> None:
    """On some macOS 27.3 machines ``tell application "Mail"`` does not
    compile (error -2741), while the bundle id does."""
    source = Path(applescript.__file__).read_text()
    assert 'tell application id "com.apple.mail"' in source
    assert 'application "Mail"' not in source


# ---------------------------------------------------------------------------
# Live-mode gate
# ---------------------------------------------------------------------------


def test_reader_role_blocks_subprocess() -> None:
    """The default ``reader`` role grants no write: ``run_osascript``
    refuses to fire."""
    assert applescript.writes_enabled() is False
    with pytest.raises(applescript.AppleScriptError, match="dry-run"):
        applescript.run_osascript('tell app "Mail" to return 1')


def test_write_gate_follows_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    for role in ("organizer", "admin"):
        monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", role)
        assert applescript.writes_enabled() is True
    monkeypatch.setenv("MAILSHEPHERD_MCP_ROLE", "reader")
    assert applescript.writes_enabled() is False


def test_legacy_live_env_still_enables_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-RBAC configs with ``APPLE_MAIL_MCP_LIVE=1`` keep working."""
    for v in ("1", "true", "yes", "TRUE"):
        monkeypatch.setenv("APPLE_MAIL_MCP_LIVE", v)
        assert applescript.writes_enabled() is True
    monkeypatch.setenv("APPLE_MAIL_MCP_LIVE", "0")
    assert applescript.writes_enabled() is False


# ---------------------------------------------------------------------------
# bulk_action - no-op verdicts
# ---------------------------------------------------------------------------


def test_protect_verdict_is_noop(fake_connect: None) -> None:
    """``protect`` returns without touching anything."""
    r = bulk.bulk_action("protect", "anyone@example.com", apply=True)
    assert r.applied is False
    assert r.reason == "verdict_is_noop"
    assert r.candidates == 0


def test_active_verdict_is_noop(fake_connect: None) -> None:
    r = bulk.bulk_action("active", "anyone@example.com", apply=True)
    assert r.applied is False
    assert r.reason == "verdict_is_noop"


def test_unknown_verdict_raises(fake_connect: None) -> None:
    with pytest.raises(ValueError, match="unknown verdict"):
        bulk.bulk_action("nuke_from_orbit", "x@y.com")


# ---------------------------------------------------------------------------
# bulk_action - dry-run / live
# ---------------------------------------------------------------------------


def test_dry_run_never_calls_subprocess(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``apply=False`` returns counts without invoking osascript."""
    calls: list[str] = []
    monkeypatch.setattr(
        applescript,
        "run_osascript",
        lambda s, **kw: calls.append(s) or "0|0\n",  # type: ignore[func-returns-value]
    )

    r = bulk.bulk_action(
        "unsubscribe_and_purge",
        "noreply@bulky.example",
        apply=False,
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )

    assert calls == []
    assert r.applied is False
    assert r.reason == "dry_run"
    assert r.candidates == 50
    assert r.resolvable == 50
    assert r.moved == 0


def test_unsubscribe_and_purge_records_snapshots(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    mock_osascript: list[str],
) -> None:
    """Live ``apply=True`` runs ensure-mailbox + move + writes snapshots."""
    r = bulk.bulk_action(
        "unsubscribe_and_purge",
        "noreply@bulky.example",
        apply=True,
        max_messages=10,
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )

    assert r.applied is True
    assert r.candidates == 10
    assert r.resolvable == 10
    assert r.moved == 10
    assert r.failed == 0
    # First call ensures mailbox, subsequent calls move messages.
    assert len(mock_osascript) >= 2
    assert "make new mailbox" in mock_osascript[0]

    # Snapshot DB now holds 10 rows under today's label.
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(conn, r.label, status="moved")
    assert len(rows) == 10
    assert all(row.message_id.startswith("rowid-") for row in rows)
    assert all(row.dest_mailbox == r.label for row in rows)

    # Per-account dest design: snapshot rows record dest_account =
    # source_account (auto-detected from the bulky-fixture's account).
    distinct_dest_accounts = {row.dest_account for row in rows}
    assert len(distinct_dest_accounts) == 1
    sole_dest = next(iter(distinct_dest_accounts))
    assert sole_dest  # non-empty UUID
    assert sole_dest == rows[0].original_account


def test_auto_dispose_only_marketing_and_only_old(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
) -> None:
    """``keep_subscribed_auto_dispose`` filters by age + marketing-only."""
    # bulky has 50 daily marketing messages spanning 50 days. With
    # auto_dispose_days=30 we expect ~20 candidates (i in 30..49).
    r = bulk.bulk_action(
        "keep_subscribed_auto_dispose",
        "noreply@bulky.example",
        apply=False,
        auto_dispose_days=30,
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )
    assert r.candidates >= 15
    assert r.candidates <= 25
    assert r.applied is False
    assert r.reason == "dry_run"

    # Elgiganten has 20 marketing + 1 transactional. With uncategorised_only
    # the transactional row must be excluded.
    r2 = bulk.bulk_action(
        "keep_subscribed_auto_dispose",
        "elgiganten@email.example",
        apply=False,
        auto_dispose_days=0,  # no age filter for this assertion
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )
    # ~20 marketing rows survive - the order confirmation is filtered
    # out. ``auto_dispose_days=0`` is interpreted as ``date_received <
    # now`` so one row dated exactly ``now`` falls off the edge.
    assert 19 <= r2.candidates <= 20


def test_bulk_action_no_candidates_short_circuits(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
) -> None:
    """Unknown sender → ``no_candidates`` without touching disk."""
    r = bulk.bulk_action(
        "unsubscribe_and_purge",
        "ghost@nowhere.example",
        apply=True,
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )
    assert r.candidates == 0
    assert r.applied is False
    assert r.reason == "no_candidates"


def test_messages_for_sender_bulk_filters_by_account_uuid(
    envelope_db: Path,
) -> None:
    """``account_uuid`` kwarg scopes candidates to that account only.

    Used by ``bulk_action`` when the user passes an explicit
    ``source_account`` to disambiguate between multiple IMAP accounts
    holding mail from the same sender (per-account dest design).
    """
    from mailshepherd_mcp.db.queries import messages_for_sender_bulk

    # Open the fixture DB with a writable connection so we can insert
    # synthetic rows for two distinct accounts. (db.connect opens
    # mode=ro - we need writes here so we go direct via sqlite3.)
    conn = sqlite3.connect(envelope_db)
    conn.row_factory = sqlite3.Row
    try:
        # Seed: same sender, two distinct accounts.
        conn.execute(
            "INSERT INTO mailboxes (url) VALUES "
            "('imap://ACCT-A/INBOX'), ('imap://ACCT-B/INBOX')"
        )
        mb_a = conn.execute(
            "SELECT ROWID FROM mailboxes WHERE url = 'imap://ACCT-A/INBOX'"
        ).fetchone()[0]
        mb_b = conn.execute(
            "SELECT ROWID FROM mailboxes WHERE url = 'imap://ACCT-B/INBOX'"
        ).fetchone()[0]
        conn.execute("INSERT INTO addresses (address) VALUES ('multi@x.example')")
        addr = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO subjects (subject) VALUES ('multi-account msg')")
        subj = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO messages (date_received, sender, subject, "
            "mailbox, deleted, flagged) VALUES (?, ?, ?, ?, 0, 0)",
            (1_700_000_000, addr, subj, mb_a),
        )
        conn.execute(
            "INSERT INTO messages (date_received, sender, subject, "
            "mailbox, deleted, flagged) VALUES (?, ?, ?, ?, 0, 0)",
            (1_700_000_001, addr, subj, mb_b),
        )
        conn.commit()

        # No filter - both accounts visible.
        all_refs = messages_for_sender_bulk(conn, "multi@x.example")
        assert len(all_refs) == 2

        # account_uuid="ACCT-A" - only ACCT-A.
        only_a = messages_for_sender_bulk(
            conn, "multi@x.example", account_uuid="ACCT-A"
        )
        assert len(only_a) == 1
        assert only_a[0].mailbox_account_uuid == "ACCT-A"

        # account_uuid="" - local-only / top-level. The two seeded
        # refs have non-empty UUIDs, so empty filter produces zero
        # results here.
        none_top = messages_for_sender_bulk(conn, "multi@x.example", account_uuid="")
        assert none_top == []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# undo
# ---------------------------------------------------------------------------


def test_undo_produces_counter_move(
    stub_actions: dict[str, Callable[..., Any]],
    snapshot_db_path: Path,
    mock_osascript: list[str],
    live_mode: None,
) -> None:
    """``undo(label)`` moves messages back and marks rows ``undone``."""
    # First apply a real move so the snapshot DB has rows.
    move_result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge",
            sender="noreply@bulky.example",
            apply=True,
            max_messages=5,
        )
    )
    label = move_result["label"]
    assert move_result["moved"] == 5

    # Reset the call recorder so we can assert exactly what undo emits.
    mock_osascript.clear()

    undo_result = _run(stub_actions["undo"](label=label))
    assert undo_result["restored"] == 5
    assert undo_result["failed"] == 0
    # At least one move-back script fired.
    assert any("destMbox" in s for s in mock_osascript)

    # Rows are now in status="undone".
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        still_moved = snapshot.snapshots_for_label(conn, label, status="moved")
        undone = snapshot.snapshots_for_label(conn, label, status="undone")
    assert still_moved == []
    assert len(undone) == 5


def test_undo_with_no_rows_returns_nothing_to_undo(
    stub_actions: dict[str, Callable[..., Any]],
    live_mode: None,
) -> None:
    r = _run(stub_actions["undo"](label="MCP-Trashed-1999-01-01"))
    assert r["restored"] == 0
    assert r["reason"] == "nothing_to_undo"


# ---------------------------------------------------------------------------
# sweep_temp_folder
# ---------------------------------------------------------------------------


def test_sweep_refuses_non_mcp_mailbox(
    stub_actions: dict[str, Callable[..., Any]],
    live_mode: None,
) -> None:
    """Anything not matching ``MCP-Trashed-YYYY-MM-DD`` is rejected."""
    r = _run(stub_actions["sweep_temp_folder"](label="INBOX"))
    assert r["reason"] == "invalid_label"
    assert r["deleted"] == 0


def test_sweep_refuses_before_cooling(
    stub_actions: dict[str, Callable[..., Any]],
    mock_osascript: list[str],
    live_mode: None,
) -> None:
    """Cooling period unmet → no subprocess, ``cooling_period_not_elapsed``."""
    move_result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge",
            sender="noreply@bulky.example",
            apply=True,
            max_messages=3,
        )
    )
    label = move_result["label"]
    mock_osascript.clear()

    r = _run(stub_actions["sweep_temp_folder"](label=label, cooling_days=7))
    assert r["reason"] == "cooling_period_not_elapsed"
    assert r["deleted"] == 0
    assert r["eligible"] == 3
    assert mock_osascript == []


def test_sweep_after_cooling_calls_permanent_delete(
    stub_actions: dict[str, Callable[..., Any]],
    snapshot_db_path: Path,
    mock_osascript: list[str],
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``newest_move_age_days >= cooling_days`` we delete & mark swept."""
    # The just-moved batch is age≈0, so drop the MIN_COOLING_DAYS hard
    # floor to 0 for this test - production keeps the 7-day floor that
    # blocks an immediate sweep.
    monkeypatch.setattr(labels, "MIN_COOLING_DAYS", 0)
    move_result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge",
            sender="noreply@bulky.example",
            apply=True,
            max_messages=3,
        )
    )
    label = move_result["label"]
    mock_osascript.clear()

    # cooling_days=0 + MIN_COOLING_DAYS=0 means the cooling check passes
    # immediately.
    r = _run(stub_actions["sweep_temp_folder"](label=label, cooling_days=0))
    assert r["reason"] == "swept"
    assert r["deleted"] == 3
    assert r["eligible"] == 3
    # The deletion script targets the temp mailbox.
    assert any(f'mailbox "{label}"' in s for s in mock_osascript)

    # Rows marked ``swept``.
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        swept = snapshot.snapshots_for_label(conn, label, status="swept")
        still_moved = snapshot.snapshots_for_label(conn, label, status="moved")
    assert len(swept) == 3
    assert still_moved == []


def test_sweep_enforces_min_cooling_floor(
    stub_actions: dict[str, Callable[..., Any]],
    mock_osascript: list[str],
    live_mode: None,
) -> None:
    """``cooling_days=0`` must NOT bypass the 7-day floor.

    A just-moved batch swept with ``cooling_days=0`` is refused with
    ``cooling_period_not_elapsed`` and the reported ``cooling_days`` is
    the enforced ``MIN_COOLING_DAYS`` (7), not the requested 0. No
    permanent-delete subprocess fires. (This is the security guarantee
    the other sweep tests monkeypatch away.)
    """
    move_result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge",
            sender="noreply@bulky.example",
            apply=True,
            max_messages=3,
        )
    )
    label = move_result["label"]
    mock_osascript.clear()

    r = _run(stub_actions["sweep_temp_folder"](label=label, cooling_days=0))
    assert r["reason"] == "cooling_period_not_elapsed"
    assert r["deleted"] == 0
    assert r["cooling_days"] == labels.MIN_COOLING_DAYS == 7
    assert mock_osascript == []


def test_sweep_nothing_to_sweep_when_label_empty(
    stub_actions: dict[str, Callable[..., Any]],
    live_mode: None,
) -> None:
    """Valid label but no ``moved`` rows → ``nothing_to_sweep``."""
    r = _run(
        stub_actions["sweep_temp_folder"](
            label="MCP-Trashed-1999-01-01", cooling_days=0
        )
    )
    assert r["reason"] == "nothing_to_sweep"
    assert r["deleted"] == 0


# ---------------------------------------------------------------------------
# snapshot DB
# ---------------------------------------------------------------------------


def test_snapshot_label_for_today_format() -> None:
    label = snapshot.snapshot_label_for_today()
    assert snapshot.is_valid_label(label)
    assert label.startswith("MCP-Trashed-")
    assert len(label) == len("MCP-Trashed-YYYY-MM-DD")


def test_snapshot_db_schema_round_trip(snapshot_db_path: Path) -> None:
    """Insert + read back + status update over the public API."""
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rid = snapshot.record_move(
            conn,
            "MCP-Trashed-2026-05-17",
            "abc@example.com",
            "imap://UUID/INBOX",
            original_account="UUID",
            dest_mailbox="MCP-Trashed-2026-05-17",
        )
        assert rid > 0
        rows = snapshot.snapshots_for_label(
            conn, "MCP-Trashed-2026-05-17", status="moved"
        )
        assert len(rows) == 1
        assert rows[0].message_id == "abc@example.com"
        snapshot.mark_status(conn, [rows[0].id], "undone")
        rows2 = snapshot.snapshots_for_label(
            conn, "MCP-Trashed-2026-05-17", status="undone"
        )
        assert len(rows2) == 1


def test_snapshot_db_uses_wal_and_busy_timeout(snapshot_db_path: Path) -> None:
    """``open_snapshot_db`` must apply WAL + busy_timeout + synchronous=NORMAL.

    Default rollback-journal mode lets concurrent ``list_snapshots`` +
    ``bulk_action`` races deadlock with ``database is locked``.
    """
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        sync = conn.execute("PRAGMA synchronous").fetchone()[0]
    assert mode.lower() == "wal"
    assert busy >= 5000
    # synchronous=NORMAL is integer ``1``; FULL is ``2``.
    assert sync == 1


def test_list_snapshots_returns_status_summary(
    stub_actions: dict[str, Callable[..., Any]],
    live_mode: None,
    mock_osascript: list[str],
) -> None:
    """``list_snapshots`` aggregates statuses per label."""
    _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge",
            sender="noreply@bulky.example",
            apply=True,
            max_messages=2,
        )
    )
    result = stub_actions["list_snapshots"](limit=10)
    assert "labels" in result
    assert len(result["labels"]) >= 1
    entry = result["labels"][0]
    assert "moved=2" in entry["status_summary"]


# ---------------------------------------------------------------------------
# Internal: Message-ID extraction
# ---------------------------------------------------------------------------


def test_extract_message_id_strips_brackets() -> None:
    assert bulk._extract_message_id("<abc@x.com>") == "abc@x.com"
    assert bulk._extract_message_id("abc@x.com") == "abc@x.com"
    assert bulk._extract_message_id("") == ""
    assert bulk._extract_message_id("not-an-email") == ""
    # Whitespace inside the id is treated as invalid (Mail's parser
    # would also choke).
    assert bulk._extract_message_id("<abc xyz@x.com>") == ""


# ---------------------------------------------------------------------------
# Internal: per-rowid resolution (no Message-ID dedup)
# ---------------------------------------------------------------------------
#
# Every ``(rowid, mailbox)`` is a message of its own, also when two share a
# Message-ID. Each one is moved and journaled by itself.


def _write_emlx(
    mail_root: Path, account: str, mbox: str, rowid: int, msg_id: str
) -> None:
    """Write a minimal ``.emlx`` with a chosen Message-ID under
    ``<account>/<mbox>.mbox/INTERNAL/Data/1/2/Messages/<rowid>.emlx``."""
    mime = f"Message-ID: <{msg_id}>\nSubject: stub\n\nbody\n".encode()
    path = (
        mail_root
        / account
        / f"{mbox}.mbox"
        / "INTERNAL"
        / "Data"
        / "1"
        / "2"
        / "Messages"
        / f"{rowid}.emlx"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"{len(mime)}\n".encode() + mime)


def test_resolve_message_ids_keeps_all_rowids_even_when_msgid_shared(
    tmp_path: Path,
) -> None:
    """Two rowids sharing one Message-ID BOTH survive resolution.

    ProtonMail Bridge exposes the same canonical message via INBOX and
    All Mail as distinct IMAP UIDs - two ``.emlx`` files on disk, two
    Envelope-Index rowids, one shared RFC 5322 Message-ID. Because the
    AppleScript move addresses each message by its number, each rowid is
    handled independently. Which mailboxes count as a source is decided
    before this, in ``messages_for_sender_bulk``.
    """
    from mailshepherd_mcp.db.queries import MessageRef
    from mailshepherd_mcp.emlx.locator import clear_cache

    clear_cache()
    mail_root = tmp_path / "MailV99"
    acct = "PROTON-UUID"
    shared_msgid = "shared-id@shop.example"

    _write_emlx(mail_root, acct, "INBOX", rowid=1001, msg_id=shared_msgid)
    _write_emlx(mail_root, acct, "All Mail", rowid=1002, msg_id=shared_msgid)

    refs = [
        MessageRef(
            rowid=1001,
            mailbox_url=f"imap://{acct}/INBOX",
            mailbox_account_uuid=acct,
            mailbox_name="INBOX",
            date_received=0,
            subject="stub",
        ),
        MessageRef(
            rowid=1002,
            mailbox_url=f"imap://{acct}/All%20Mail",
            mailbox_account_uuid=acct,
            mailbox_name="All Mail",
            date_received=0,
            subject="stub",
        ),
    ]

    resolved, unresolved = bulk._resolve_message_ids(refs, mail_root=mail_root)
    assert unresolved == []
    assert len(resolved) == 2
    assert {ref.mailbox_name for ref, _ in resolved} == {"INBOX", "All Mail"}
    # Both refs carry the same Message-ID (no dedup).
    assert {msgid for _, msgid in resolved} == {shared_msgid}


def test_resolve_message_ids_keeps_distinct_message_ids(tmp_path: Path) -> None:
    """Two rowids with DIFFERENT Message-IDs both survive."""
    from mailshepherd_mcp.db.queries import MessageRef
    from mailshepherd_mcp.emlx.locator import clear_cache

    clear_cache()
    mail_root = tmp_path / "MailV99"
    acct = "PROTON-UUID"
    _write_emlx(mail_root, acct, "INBOX", rowid=2001, msg_id="a@x.example")
    _write_emlx(mail_root, acct, "INBOX", rowid=2002, msg_id="b@x.example")

    refs = [
        MessageRef(
            rowid=rid,
            mailbox_url=f"imap://{acct}/INBOX",
            mailbox_account_uuid=acct,
            mailbox_name="INBOX",
            date_received=0,
            subject="stub",
        )
        for rid in (2001, 2002)
    ]
    resolved, unresolved = bulk._resolve_message_ids(refs, mail_root=mail_root)
    assert unresolved == []
    assert len(resolved) == 2
    assert {m for _, m in resolved} == {"a@x.example", "b@x.example"}


# ---------------------------------------------------------------------------
# Internal: Message-ID extraction edge cases
# ---------------------------------------------------------------------------


def test_extract_message_id_handles_nested_brackets() -> None:
    """Some mailing-list software double-wraps Message-IDs."""
    assert bulk._extract_message_id("<<abc@x.com>>") == "abc@x.com"


def test_extract_message_id_takes_first_when_multiple() -> None:
    """When the header carries multiple ``<...>`` tokens, take the first.

    This shouldn't happen in well-formed mail (References, not
    Message-ID, carries multiple ids), but some clients emit it and
    Mail.app's parser takes the first too.
    """
    assert bulk._extract_message_id("<a@x.com> <b@x.com>") == "a@x.com"


def test_extract_message_id_rejects_garbage() -> None:
    """Anything without ``@`` or with embedded whitespace/brackets fails."""
    assert bulk._extract_message_id("") == ""
    assert bulk._extract_message_id("no-at-sign") == ""
    assert bulk._extract_message_id("<garbage>") == ""


# ---------------------------------------------------------------------------
# on_chunk_complete callback - atomicity fix
# ---------------------------------------------------------------------------


def test_execute_reports_each_chunk(
    live_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The callback gets the result of its own chunk, so the journal can be
    updated as the work goes on."""
    monkeypatch.setattr(applescript, "run_osascript", _say_moved)
    monkeypatch.setattr(applescript, "BATCH_SIZE", 50)
    seen: list[tuple[int, int]] = []
    result = applescript.execute(
        _targets(120), on_chunk_complete=lambda c, r: seen.append((len(c), r.moved))
    )
    assert seen == [(50, 50), (50, 50), (20, 20)]
    assert (result.moved, result.failed, result.attempted) == (120, 0, 120)


def test_execute_reports_finished_chunks_before_a_later_one_raises(
    live_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the journal loses track of mail that has already moved."""
    calls = {"n": 0}

    def fake(script: str, **_kw: object) -> str:
        calls["n"] += 1
        if calls["n"] == 3:
            raise applescript.AppleScriptError("Mail.app timed out")
        return _say_moved(script)

    monkeypatch.setattr(applescript, "run_osascript", fake)
    monkeypatch.setattr(applescript, "BATCH_SIZE", 50)
    seen: list[int] = []
    with pytest.raises(applescript.AppleScriptError, match="confirmed 100 of 150"):
        applescript.execute(
            _targets(150), on_chunk_complete=lambda c, _r: seen.append(len(c))
        )
    assert seen == [50, 50]


def test_one_script_fits_the_client_timeout_on_a_slow_account() -> None:
    """Moving one message on a Proton account once took 5.8 seconds. Clients give
    up after about 60, and a script can't be stopped halfway."""
    assert applescript.BATCH_SIZE * 5.8 < bulk.WALL_BUDGET_SECONDS


def test_bulk_action_partial_failure_still_records_completed_chunks(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    fake_mail: FakeMail,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a later chunk raises, the journal still has the chunks that
    succeeded, so ``undo`` can restore them."""
    monkeypatch.setattr(applescript, "BATCH_SIZE", 20)
    fake_mail.fail_on_script[2] = applescript.AppleScriptError("Mail.app timed out")
    with pytest.raises(applescript.AppleScriptError, match="confirmed 20 of 50"):
        bulk.bulk_action(
            "unsubscribe_and_purge",
            "noreply@bulky.example",
            apply=True,
            mail_root=mail_tree,
            snapshot_db_path=snapshot_db_path,
        )
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(
            conn, snapshot.snapshot_label_for_today(), status="moved"
        )
    assert len(rows) == 20


def test_copies_of_one_message_are_journaled_one_by_one(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same message can lie in two mailboxes. When one copy fails, only
    its own row may say so, and undo must bring the other one home."""
    acct = "AAAA-BBBB-CCCC"
    rowids = [fake_mail.add(acct, box, "twin@x") for box in ("INBOX", "Archive")]
    _send_from(fake_mail.envelope_db, "twin@shop.example", rowids)
    real_run = fake_mail.run

    def archive_is_locked(script: str, **kw: Any) -> str:
        if "move msg" in script and 'set srcMbox to mailbox "Archive"' in script:
            return f"0|1\nFAIL:{rowids[1]}\tArchive is locked\n"
        return real_run(script, **kw)

    monkeypatch.setattr(applescript, "run_osascript", archive_is_locked)
    monkeypatch.setattr(applescript, "BATCH_SIZE", 1)
    result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge", sender="twin@shop.example", apply=True
        )
    )
    assert (result["moved"], result["failed"]) == (1, 1)
    assert result["errors"] == ["Archive is locked"]
    label = result["label"]
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(conn, label, status=None)
    assert {(r.original_mailbox_url, r.status) for r in rows} == {
        (f"imap://{acct}/INBOX", "moved"),
        (f"imap://{acct}/Archive", "failed"),
    }
    assert _run(stub_actions["undo"](label=label))["restored"] == 1
    assert fake_mail.where("twin@x") == ["Archive", "INBOX"]


def test_execute_respects_wall_budget(
    live_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk only starts if one as slow as the last one still fits.

    Deterministic fake clock: each call "takes" 0.15 s.
    """
    import time

    clock = {"now": 0.0}

    def instant(script: str, **_kw: object) -> str:
        clock["now"] += 0.15
        return _say_moved(script)

    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(applescript, "run_osascript", instant)
    monkeypatch.setattr(applescript, "BATCH_SIZE", 50)
    result = applescript.execute(_targets(500), wall_budget_seconds=0.4)
    # At 0.0 → run, at 0.15 → run (ends at 0.30). At 0.30 a third chunk
    # would end at 0.45, past the budget → stop.
    assert result.moved == result.attempted == 100
    assert clock["now"] <= 0.4


def test_a_cut_off_run_says_partial_and_can_be_finished(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget cuts a move and an undo short. Both say how much is left,
    and the next call does exactly that."""
    monkeypatch.setattr(applescript, "BATCH_SIZE", 20)
    monkeypatch.setattr(bulk, "WALL_BUDGET_SECONDS", 0.0)  # one chunk per call
    move = {
        "verdict": "unsubscribe_and_purge",
        "sender": "noreply@bulky.example",
        "apply": True,
    }
    seen = []
    for tool, args in [("bulk_action", move)] * 3 + [
        ("undo", {"label": snapshot.snapshot_label_for_today()})
    ] * 3:
        r = _run(stub_actions[tool](**args))
        assert r["failed"] == 0
        done = r["moved"] if tool == "bulk_action" else r["restored"]
        seen.append((tool, done, r.get("remaining", 0), r.get("partial", False)))
    assert seen == [
        ("bulk_action", 20, 30, True),
        ("bulk_action", 20, 10, True),
        ("bulk_action", 10, 0, False),
        ("undo", 20, 30, True),
        ("undo", 20, 10, True),
        ("undo", 10, 0, False),
    ]


@pytest.mark.parametrize(
    ("tool", "done"), [("undo", "undone"), ("sweep_temp_folder", "swept")]
)
def test_finished_chunks_are_marked_when_a_later_one_raises(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    done: str,
) -> None:
    """Otherwise the journal says something else than Mail."""
    _seed_label(fake_mail, snapshot_db_path, [f"id{i}@x.example" for i in range(60)])
    monkeypatch.setattr(applescript, "BATCH_SIZE", 20)
    fake_mail.fail_on_script[3] = applescript.AppleScriptError("chunk 3 failed")
    with pytest.raises(applescript.AppleScriptError, match="confirmed 40 of 60"):
        _run(stub_actions[tool](label=_OLD_LABEL))
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        assert len(snapshot.snapshots_for_label(conn, _OLD_LABEL, status=done)) == 40
        assert len(snapshot.snapshots_for_label(conn, _OLD_LABEL)) == 20


def test_undo_restores_two_copies_from_the_same_mailbox(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
) -> None:
    """Two copies with the same Message-ID are two messages with their own
    number and their own row. None may be left behind."""
    _seed_label(fake_mail, snapshot_db_path, ["dup@x", "dup@x"])
    result = _run(stub_actions["undo"](label=_OLD_LABEL))
    assert (result["restored"], result["failed"]) == (2, 0)
    assert fake_mail.where("dup@x") == ["INBOX", "INBOX"]
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        assert snapshot.snapshots_for_label(conn, _OLD_LABEL) == []


def test_bulk_action_tool_is_async(
    stub_actions: dict[str, Callable[..., Any]],
) -> None:
    """The three mutation tool functions must be coroutines so FastMCP
    doesn't block the event loop on long osascript runs.
    """
    import inspect

    for name in ("bulk_action", "undo", "sweep_temp_folder"):
        fn = stub_actions[name]
        assert inspect.iscoroutinefunction(fn), (
            f"tool {name!r} must be ``async def`` so FastMCP can keep "
            f"the event loop responsive during osascript work"
        )


def test_bulk_action_serialises_mutations_across_calls(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent ``bulk_action`` calls must serialise - Mail.app's
    AppleScript surface deadlocks on parallel mutations.
    """
    import asyncio
    import threading
    import time

    in_flight = {"n": 0, "peak": 0}
    counter_lock = threading.Lock()

    def slow(script: str, **_kw: object) -> str:
        with counter_lock:
            in_flight["n"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["n"])
        time.sleep(0.05)
        with counter_lock:
            in_flight["n"] -= 1
        return fake_mail.run(script)

    monkeypatch.setattr(applescript, "run_osascript", slow)

    async def runner() -> None:
        await asyncio.gather(
            stub_actions["bulk_action"](
                verdict="unsubscribe_and_purge",
                sender="noreply@bulky.example",
                apply=True,
                max_messages=2,
            ),
            stub_actions["bulk_action"](
                verdict="unsubscribe_and_purge",
                sender="noreply@bulky.example",
                apply=True,
                max_messages=2,
            ),
        )

    asyncio.run(runner())
    # Peak should never exceed 1 if the lock works.
    assert in_flight["peak"] == 1


def test_mutation_lock_is_reentrant() -> None:
    """The tools hold it for a whole operation and ``run_osascript`` takes it
    again per chunk on the same thread."""
    with _lock.MUTATION_LOCK, _lock.MUTATION_LOCK:
        pass


def test_mutation_lock_holds_across_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Desktop and Claude Code each run their own server. The second
    one gets a clear error, and a killed holder leaves nothing locked."""
    holder = (
        "import pathlib, sys, time\n"
        "from mailshepherd_mcp.actions import _lock\n"
        "_lock.LOCK_PATH = pathlib.Path(sys.argv[1])\n"
        "with _lock.MUTATION_LOCK:\n"
        "    print('held', flush=True)\n"
        "    time.sleep(60)\n"
    )
    monkeypatch.setattr(_lock, "WAIT_SECONDS", 0.2)
    with subprocess.Popen(
        [sys.executable, "-c", holder, str(_lock.LOCK_PATH)],
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline() == "held\n"
            with pytest.raises(_lock.MailBusyError), _lock.MUTATION_LOCK:
                pass
        finally:
            proc.kill()
    with _lock.MUTATION_LOCK:
        pass


def test_preview_does_not_wait_for_a_running_move(
    stub_actions: dict[str, Callable[..., Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run never talks to Mail, so it needs no lock."""
    monkeypatch.setattr(_lock, "WAIT_SECONDS", 0.2)
    with _lock.MUTATION_LOCK:  # held by this thread; the tool runs in another
        result = _run(
            stub_actions["bulk_action"](
                verdict="unsubscribe_and_purge", sender="noreply@bulky.example"
            )
        )
    assert result["reason"] == "dry_run"


def test_bulk_action_protect_guard_blocks_transactional_sender(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    mock_osascript: list[str],
) -> None:
    """Server-side: if the sender has ANY transactional-shaped subject in
    the candidate set, ``unsubscribe_and_purge`` aborts with
    ``reason="sender_is_protected"`` - even if the LLM passed a
    misclassified verdict. See docs/architecture.md invariant.
    """
    # elgiganten has 20 marketing + 1 transactional ("Ordrebekræftelse").
    r = bulk.bulk_action(
        "unsubscribe_and_purge",
        "elgiganten@email.example",
        apply=True,
        max_messages=50,
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )
    assert r.applied is False
    assert r.reason == "sender_is_protected"
    # No osascript fired (not even the ensure-mailbox).
    assert mock_osascript == []


def test_quote_rejects_control_chars() -> None:
    """``_quote`` raises on CR/LF/control chars - they'd inject newlines
    into the AppleScript and trigger Mail.app parse hangs.
    """
    for bad in ("with\nnewline", "with\rcr", "with\x00null", "with\ttab"):
        with pytest.raises(ValueError, match="control character"):
            applescript._quote(bad)


def test_quote_allows_printable_punctuation() -> None:
    """Normal mailbox names with spaces, slashes, quotes still work."""
    assert applescript._quote("INBOX") == '"INBOX"'
    assert applescript._quote('Has "quotes"') == '"Has \\"quotes\\""'
    assert applescript._quote("Work/Projects") == '"Work/Projects"'


def test_messages_for_sender_bulk_excludes_mcp_trashed_mailboxes(
    envelope_db: Path,
) -> None:
    """Partial-resume safety: after a bulk_action moves messages to
    MCP-Trashed-X, the next bulk_action must NOT re-select them.

    Without this filter, the second call corrupts the snapshot DB by
    writing rows whose original_mailbox_url points at the temp folder.
    """
    from mailshepherd_mcp.db.queries import messages_for_sender_bulk

    # Open the fixture DB with a writable connection so we can insert
    # a synthetic MCP-Trashed row. (db.connect opens mode=ro - we need
    # writes here so we go direct via sqlite3.)
    conn = sqlite3.connect(envelope_db)
    conn.row_factory = sqlite3.Row
    try:
        # Insert a synthetic MCP-Trashed mailbox URL into the fixture.
        conn.execute(
            "INSERT INTO mailboxes (url) VALUES "
            "('imap://FAKE-UUID/MCP-Trashed-2026-05-18')"
        )
        mcp_mbox_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        # Insert an address + message pointing at it.
        conn.execute("INSERT INTO addresses (address) VALUES ('bulky@trashed.example')")
        addr_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO subjects (subject) VALUES ('moved newsletter')")
        subj_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO messages (date_received, sender, subject, "
            "mailbox, deleted, flagged) VALUES (?, ?, ?, ?, 0, 0)",
            (1_700_000_000, addr_id, subj_id, mcp_mbox_id),
        )
        conn.commit()

        # Default ``exclude_mcp_trashed=True`` must filter it out.
        refs = messages_for_sender_bulk(conn, "bulky@trashed.example")
        assert refs == []

        # Explicit ``exclude_mcp_trashed=False`` shows it.
        refs_unfiltered = messages_for_sender_bulk(
            conn, "bulky@trashed.example", exclude_mcp_trashed=False
        )
        assert len(refs_unfiltered) == 1
    finally:
        conn.close()


def test_render_script_emits_path_form_mailbox() -> None:
    """Nested mailboxes use Mail's own PATH form, ``mailbox "Work/Projects"``.

    It is the only form that also reaches mailboxes whose name contains a
    LITERAL ``/`` (creatable via rename; verified live 2026-07-07 on local
    nested, local slash-named, and IMAP nested mailboxes).
    """
    script = applescript.render_script(
        [Target(1, "a@x", Place("U", "Work/Projects"), Place("U", "Folders/X"))]
    )
    assert 'mailbox "Work/Projects" of srcAcct' in script
    assert 'mailbox "Folders/X" of destAcct' in script
    assert "of mailbox" not in script


def test_mailbox_path_expr_handles_slash_and_normalises() -> None:
    """The path expr quotes the FULL path as one name (slash-named and
    nested mailboxes are addressed identically - Mail's own model
    conflates them), drops empty segments, and fails on empty names."""
    assert applescript._mailbox_path_expr("INBOX") == 'mailbox "INBOX"'
    assert (
        applescript._mailbox_path_expr("Work/Projects", "srcAcct")
        == 'mailbox "Work/Projects" of srcAcct'
    )
    # Leading/trailing/double slashes normalise away.
    assert applescript._mailbox_path_expr("/Work//Projects/") == (
        'mailbox "Work/Projects"'
    )
    with pytest.raises(ValueError, match="empty mailbox_name"):
        applescript._mailbox_path_expr("//")


def test_snapshot_record_move_round_trips_dest_account(
    snapshot_db_path: Path,
) -> None:
    """``record_move`` accepts ``dest_account`` and ``snapshots_for_label``
    reads it back. Required so undo/sweep can target the right account
    days later (per-account dest design v1→v2).
    """
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        snapshot.record_move(
            conn,
            "MCP-Trashed-2026-05-18",
            "abc@example.com",
            "imap://U/INBOX",
            original_account="U",
            dest_mailbox="MCP-Trashed-2026-05-18",
            dest_account="U",
        )
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(
            conn, "MCP-Trashed-2026-05-18", status="moved"
        )
    assert len(rows) == 1
    assert rows[0].dest_account == "U"


def test_snapshot_db_migrates_v1_to_v2_adds_dest_account_column(
    tmp_path: Path,
) -> None:
    """Legacy v1 DB (no dest_account column) gets the column added on
    first open via ``open_snapshot_db``. Existing rows have
    ``dest_account=''``. Required for users running an existing
    snapshot DB created before this change.
    """
    import sqlite3

    db_path = tmp_path / "legacy.db"
    # Hand-build a v1 DB: the pre-v2 schema + user_version=1 + one
    # legacy row.
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL,
            message_id TEXT NOT NULL,
            original_mailbox_url TEXT NOT NULL,
            original_account TEXT NOT NULL DEFAULT '',
            dest_mailbox TEXT NOT NULL DEFAULT '',
            moved_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'moved',
            reason TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO snapshots ("
        " label, message_id, original_mailbox_url,"
        " original_account, dest_mailbox, moved_at"
        ") VALUES (?, ?, ?, ?, ?, ?)",
        (
            "MCP-Trashed-2026-05-17",
            "legacy@x.example",
            "imap://OLD/INBOX",
            "OLD",
            "MCP-Trashed-2026-05-17",
            "2026-05-17T10:00:00+00:00",
        ),
    )
    conn.commit()
    conn.close()

    # Open via the production code path; migration runs.
    with snapshot.open_snapshot_db(db_path) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        col_info = conn.execute(
            "SELECT name FROM pragma_table_info('snapshots')"
        ).fetchall()
        cols = {r[0] for r in col_info}
        legacy = conn.execute(
            "SELECT dest_account FROM snapshots WHERE message_id = ?",
            ("legacy@x.example",),
        ).fetchone()

    assert version == 2
    assert "dest_account" in cols
    assert legacy[0] == ""  # legacy row got default


def test_bulk_action_refuses_multi_account_with_account_list(
    envelope_db: Path,
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    mock_osascript: list[str],
) -> None:
    """When candidates span >1 account and source_account is not
    given, refuse with ``reason='multiple_source_accounts'`` and
    return the per-account candidate counts so the LLM can prompt
    the user (per-account dest design).
    """
    # Seed the synthetic mail_tree with .emlx files for the rowids
    # we're about to insert. _write_emlx is defined in this test
    # file already.
    rowids_a = [9001, 9002, 9003]
    rowids_b = [9004]
    for rid in rowids_a:
        _write_emlx(mail_tree, "ACCT-A", "INBOX", rid, f"a{rid}@x.example")
    for rid in rowids_b:
        _write_emlx(mail_tree, "ACCT-B", "INBOX", rid, f"b{rid}@x.example")

    # Write directly with sqlite3 (envelope_mod.connect opens readonly;
    # fake_connect patches that readonly path for bulk_action's use).
    conn = sqlite3.connect(envelope_db)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "INSERT INTO mailboxes (url) VALUES "
            "('imap://ACCT-A/INBOX'), ('imap://ACCT-B/INBOX')"
        )
        mb_a = conn.execute(
            "SELECT ROWID FROM mailboxes WHERE url='imap://ACCT-A/INBOX'"
        ).fetchone()[0]
        mb_b = conn.execute(
            "SELECT ROWID FROM mailboxes WHERE url='imap://ACCT-B/INBOX'"
        ).fetchone()[0]
        conn.execute("INSERT INTO addresses (address) VALUES ('cross@x.example')")
        addr = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO subjects (subject) VALUES ('cross-acct msg')")
        subj = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        for rid, mb in zip(rowids_a, [mb_a, mb_a, mb_a], strict=False):
            conn.execute(
                "INSERT INTO messages (ROWID, date_received, sender, subject, "
                "mailbox, deleted, flagged) VALUES (?, ?, ?, ?, ?, 0, 0)",
                (rid, 1_700_000_000 + rid, addr, subj, mb),
            )
        for rid in rowids_b:
            conn.execute(
                "INSERT INTO messages (ROWID, date_received, sender, subject, "
                "mailbox, deleted, flagged) VALUES (?, ?, ?, ?, ?, 0, 0)",
                (rid, 1_700_000_000 + rid, addr, subj, mb_b),
            )
        conn.commit()
    finally:
        conn.close()

    r = bulk.bulk_action(
        "unsubscribe_and_purge",
        "cross@x.example",
        apply=True,
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )
    assert r.applied is False
    assert r.reason == "multiple_source_accounts"
    assert r.moved == 0
    # No osascript fired.
    assert mock_osascript == []
    # Accounts list populated with both, with correct counts.
    assert r.accounts is not None
    uuids = {a["uuid"] for a in r.accounts}
    assert uuids == {"ACCT-A", "ACCT-B"}
    counts = {a["uuid"]: a["candidate_count"] for a in r.accounts}
    assert counts["ACCT-A"] == 3
    assert counts["ACCT-B"] == 1
    # Also confirm the refusal happened BEFORE any snapshot row was
    # written. A future refactor that accidentally writes rows before
    # the refusal gate would slip past the ``mock_osascript == []``
    # check above.
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        # No label was set on a refused call; check there are NO rows
        # of any kind under any label for this snapshot DB.
        all_rows = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert all_rows == 0


def test_bulk_action_explicit_source_account_with_no_match_returns_no_candidates(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    mock_osascript: list[str],
) -> None:
    """With explicit ``source_account=<nonsense>``, the candidate query
    returns nothing and bulk_action short-circuits to ``no_candidates``
    without firing any osascript (per-account dest design).
    """
    r = bulk.bulk_action(
        "unsubscribe_and_purge",
        "noreply@bulky.example",
        apply=True,
        max_messages=10,
        source_account="UNKNOWN-ACCT-UUID",
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )
    assert r.applied is False
    assert r.reason == "no_candidates"
    assert mock_osascript == []


# ---------------------------------------------------------------------------
# Issue-A regression guards: id-walk, not by-name, for all three renderers
# ---------------------------------------------------------------------------


def test_render_script_resolves_accounts_by_id_not_by_name() -> None:
    """Mail's ``account "<X>"`` looks up by display NAME, which the user can
    change. The index has the account's UUID, so the scripts walk the
    accounts and compare ids."""
    script = applescript.render_script(
        [Target(1, "a@x", Place("SRC-UUID", "INBOX"), Place("DEST-UUID", "X"))]
    )
    assert script.count("(id of acct as string)") == 2
    assert 'account "' not in script


def test_render_ensure_mailbox_script_resolves_account_by_id_not_by_name() -> None:
    """Same invariant for ensure-mailbox."""
    script = applescript.render_ensure_mailbox_script(
        "MCP-Trashed-X", account="ACCT-UUID"
    )
    assert "(id of acct as string)" in script
    assert 'set acct to account "ACCT-UUID"' not in script
    # The new ensure path uses the bound acct from the walk.
    assert (
        'make new mailbox with properties {name:"MCP-Trashed-X"} at mailAcct' in script
    )


# ---------------------------------------------------------------------------
# Proton-Bridge folder-namespace resolution (2026-07-07)
# ---------------------------------------------------------------------------
#
# Proton Bridge silently refuses top-level IMAP CREATE: ``make new
# mailbox ... at acct`` returns without error and the mailbox never
# exists. The temp mailbox then materialises under ``Folders/<label>``
# and every layer that binds it (move dest, undo source, sweep target)
# must use the RESOLVED path. Found live 2026-07-07 - the per-account
# dest design had never been live-verified against a Bridge account.


def test_render_ensure_mailbox_script_verifies_and_falls_back_to_namespace() -> None:
    script = applescript.render_ensure_mailbox_script("MCP-Trashed-X", account="U-1")
    # Both creation attempts present, in order: top-level then namespaced.
    assert (
        'make new mailbox with properties {name:"MCP-Trashed-X"} at mailAcct' in script
    )
    assert (
        'make new mailbox with properties {name:"Folders/MCP-Trashed-X"} at mailAcct'
        in script
    )
    # Verification returns the shape that actually exists.
    assert 'if (exists mailbox "MCP-Trashed-X" of mailAcct) then return' in script
    assert (
        'if (exists mailbox "Folders/MCP-Trashed-X" of mailAcct) then return' in script
    )
    # Loud failure when neither shape materialises - a silent no-op here
    # sends every subsequent move into a nonexistent destination.
    assert "cannot create mailbox" in script


def test_ensure_mailbox_exists_returns_namespaced_path(
    monkeypatch: pytest.MonkeyPatch,
    live_mode: None,
) -> None:
    monkeypatch.setattr(
        applescript, "run_osascript", lambda s, **kw: "Folders/MCP-Trashed-X\n"
    )
    assert (
        applescript.ensure_mailbox_exists("MCP-Trashed-X", account="U-1")
        == "Folders/MCP-Trashed-X"
    )


def test_ensure_mailbox_exists_falls_back_to_name_on_empty_stdout(
    monkeypatch: pytest.MonkeyPatch,
    live_mode: None,
) -> None:
    monkeypatch.setattr(applescript, "run_osascript", lambda s, **kw: "\n")
    assert applescript.ensure_mailbox_exists("MCP-Trashed-X") == "MCP-Trashed-X"


def test_proton_review_mailbox_is_used_by_move_journal_and_undo(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
) -> None:
    """Proton Bridge puts the review mailbox under ``Folders/``. The move, the
    journal and undo must all use that path, and the label stays clean."""
    fake_mail.proton = True
    r = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge",
            sender="noreply@bulky.example",
            apply=True,
            max_messages=5,
        )
    )
    label = r["label"]
    assert (r["moved"], r["dest_mailbox"]) == (5, f"Folders/{label}")
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(conn, label)
    assert [row.dest_mailbox for row in rows] == [f"Folders/{label}"] * 5
    assert fake_mail.where(rows[0].message_id) == [f"Folders/{label}"]

    undone = _run(stub_actions["undo"](label=label))
    assert (undone["restored"], undone["failed"]) == (5, 0)
    assert fake_mail.where(rows[0].message_id) == ["INBOX"]


def test_sweep_cooling_measures_newest_move_not_oldest(
    stub_actions: dict[str, Callable[..., Any]],
    snapshot_db_path: Path,
    mock_osascript: list[str],
    live_mode: None,
) -> None:
    """Review 2026-10-14: re-using a label
    whose first move has cooled must NOT let a fresh move into the same
    label skip the cooling period. Sweep gates on MAX(moved_at)."""
    label = "MCP-Trashed-2026-05-18"
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        snapshot.record_move(
            conn,
            label,
            "old@x.example",
            "imap://U/INBOX",
            original_account="U",
            dest_mailbox=label,
        )
        conn.execute(
            "UPDATE snapshots SET moved_at = '2026-01-01T00:00:00+00:00' "
            "WHERE label = ?",
            (label,),
        )
        snapshot.record_move(
            conn,
            label,
            "fresh@x.example",
            "imap://U/INBOX",
            original_account="U",
            dest_mailbox=label,
        )

    r = _run(stub_actions["sweep_temp_folder"](label=label, cooling_days=7))
    assert r["reason"] == "cooling_period_not_elapsed"
    assert r["deleted"] == 0
    assert r["newest_move_age_days"] < 1
    assert mock_osascript == []


def test_messages_for_sender_bulk_keeps_full_subject(envelope_db: Path) -> None:
    """Review 2026-10-14: the transactional guard scans
    ``MessageRef.subject``. A keyword past char 100 was cut off by a
    ``substr(..., 1, 100)`` and slipped through the guard."""
    from mailshepherd_mcp.db.queries import messages_for_sender_bulk

    long_subject = "Weekly deals and news " * 6 + "Invoice #1234"
    assert len(long_subject) > 100
    conn = sqlite3.connect(envelope_db)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("INSERT INTO mailboxes (url) VALUES ('imap://FAKE-UUID/INBOX')")
        mbox_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO addresses (address) VALUES ('long@subj.example')")
        addr_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO subjects (subject) VALUES (?)", (long_subject,))
        subj_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO messages (date_received, sender, subject, "
            "mailbox, deleted, flagged) VALUES (?, ?, ?, ?, 0, 0)",
            (1_700_000_000, addr_id, subj_id, mbox_id),
        )
        conn.commit()

        refs = messages_for_sender_bulk(conn, "long@subj.example")
        assert len(refs) == 1
        assert refs[0].subject == long_subject
        assert is_protected_subject(refs[0].subject)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# undo / sweep after a failure
# ---------------------------------------------------------------------------

_OLD_LABEL = "MCP-Trashed-2026-01-01"


def _seed_label(
    mail: FakeMail,
    snapshot_db_path: Path,
    message_ids: list[str],
    home: str = "INBOX",
) -> None:
    """Put messages in an old review mailbox, with a journal row for each."""
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        for msg_id in message_ids:
            mail.add("U", _OLD_LABEL, msg_id)
            snapshot.record_move(
                conn,
                _OLD_LABEL,
                msg_id,
                f"imap://U/{home}",
                original_account="U",
                dest_mailbox=_OLD_LABEL,
                dest_account="U",
            )
        conn.execute("UPDATE snapshots SET moved_at = '2026-01-01T00:00:00+00:00'")
    with sqlite3.connect(mail.envelope_db) as conn:
        conn.execute("INSERT INTO mailboxes (url) VALUES (?)", (f"imap://U/{home}",))
    conn.close()


def _send_from(envelope_db: Path, address: str, rowids: list[int]) -> None:
    """Make ``address`` the sender of the messages."""
    with sqlite3.connect(envelope_db) as conn:
        sender = conn.execute(
            "INSERT INTO addresses (address) VALUES (?)", (address,)
        ).lastrowid
        conn.executemany(
            "UPDATE messages SET sender = ?, unsubscribe_type = 1 WHERE ROWID = ?",
            [(sender, rowid) for rowid in rowids],
        )
    conn.close()


@pytest.mark.parametrize(
    ("tool", "counter", "done", "ends_in"),
    [
        ("undo", "restored", "undone", "INBOX"),
        ("sweep_temp_folder", "deleted", "swept", "Trash"),
    ],
)
def test_failed_messages_can_be_retried(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
    tool: str,
    counter: str,
    done: str,
    ends_in: str,
) -> None:
    """A failure may be temporary. It used to mark the row ``failed``, and no
    later call looked at it again: the mail was stuck in the review mailbox."""
    _seed_label(fake_mail, snapshot_db_path, ["a@x.example", "b@x.example"])
    fake_mail.refuse["b@x.example"] = "Mail got an error: the server is busy"

    first = _run(stub_actions[tool](label=_OLD_LABEL))
    assert (first[counter], first["failed"]) == (1, 1)
    assert first["failed_message_ids"] == ["b@x.example"]
    assert first["errors"] == ["Mail got an error: the server is busy"]
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        left = snapshot.snapshots_for_label(conn, _OLD_LABEL)
    assert [r.message_id for r in left] == ["b@x.example"]
    assert left[0].reason.endswith("_failed")

    fake_mail.refuse.clear()
    second = _run(stub_actions[tool](label=_OLD_LABEL))
    assert (second[counter], second["failed"]) == (1, 0)
    assert "errors" not in second
    assert fake_mail.where("a@x.example") == fake_mail.where("b@x.example") == [ends_in]
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(conn, _OLD_LABEL, status=None)
    assert {r.status for r in rows} == {done}


@pytest.mark.parametrize("tool", ["undo", "sweep_temp_folder"])
def test_a_message_that_left_the_review_mailbox_is_reported(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
    tool: str,
) -> None:
    """The user moved it, or Mail's index is behind. The rest goes on, and the
    row stays open for the next call."""
    _seed_label(fake_mail, snapshot_db_path, ["here@x", "gone@x"])
    with sqlite3.connect(fake_mail.envelope_db) as conn:
        conn.execute(
            "DELETE FROM messages WHERE global_message_id = (SELECT ROWID FROM "
            "message_global_data WHERE message_id_header = '<gone@x>')"
        )
    conn.close()

    result = _run(stub_actions[tool](label=_OLD_LABEL))
    assert result["failed"] == 1
    assert result["failed_message_ids"] == ["gone@x"]
    assert "not in the review mailbox" in result["errors"][0]
    assert "partial" not in result
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        left = snapshot.snapshots_for_label(conn, _OLD_LABEL)
    assert [r.message_id for r in left] == ["gone@x"]


@pytest.mark.parametrize("tool", ["undo", "sweep_temp_folder"])
def test_mail_without_a_journal_row_stays_in_the_review_mailbox(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
    tool: str,
) -> None:
    """The user may put mail there by hand. It is not ours to move, and a
    mailbox with the same name in another account isn't either."""
    _seed_label(fake_mail, snapshot_db_path, ["ours@x"])
    fake_mail.add("U", _OLD_LABEL, "theirs@x")
    fake_mail.add("OTHER", _OLD_LABEL, "ours@x")

    result = _run(stub_actions[tool](label=_OLD_LABEL))
    assert result["failed"] == 0
    assert fake_mail.where("theirs@x") == [_OLD_LABEL]
    assert _OLD_LABEL in fake_mail.where("ours@x")
    assert len(fake_mail.where("ours@x")) == 2


def test_undo_to_a_deleted_mailbox_keeps_the_mail_and_says_why(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
) -> None:
    _seed_label(fake_mail, snapshot_db_path, ["a@x"], home="Old")
    with sqlite3.connect(fake_mail.envelope_db) as conn:
        conn.execute("DELETE FROM mailboxes WHERE url = 'imap://U/Old'")
    conn.close()
    result = _run(stub_actions["undo"](label=_OLD_LABEL))
    assert (result["restored"], result["failed"]) == (0, 1)
    assert "Can't get mailbox" in result["errors"][0]
    assert fake_mail.where("a@x") == [_OLD_LABEL]


def test_undo_finds_messages_by_file_when_the_index_has_no_id(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What ``bulk_action`` can move without an id in the index, ``undo`` must
    be able to bring back the same way."""
    _seed_label(fake_mail, snapshot_db_path, ["filed@x"])
    with sqlite3.connect(fake_mail.envelope_db) as conn:
        [(rowid,)] = conn.execute(
            "SELECT m.ROWID FROM messages m JOIN message_global_data g "
            "ON g.ROWID = m.global_message_id WHERE message_id_header = '<filed@x>'"
        ).fetchall()
        conn.execute("UPDATE message_global_data SET message_id_header = NULL")
    conn.close()
    _write_emlx(mail_tree, "U", _OLD_LABEL, rowid, "filed@x")
    monkeypatch.setattr(applescript, "run_osascript", _say_moved)
    result = _run(stub_actions["undo"](label=_OLD_LABEL))
    assert (result["restored"], result["failed"]) == (1, 0)


def test_undo_without_access_to_the_index_is_an_error(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without Full Disk Access every message looks gone. Say so instead."""
    _seed_label(fake_mail, snapshot_db_path, ["a@x"])

    def _denied(_path: Path | None = None) -> None:
        raise FullDiskAccessError("no access")

    monkeypatch.setattr(bulk, "connect", _denied)
    with pytest.raises(FullDiskAccessError):
        _run(stub_actions["undo"](label=_OLD_LABEL))


def test_a_number_that_now_belongs_to_another_message_is_left_alone(
    stub_actions: dict[str, Callable[..., Any]],
    fake_mail: FakeMail,
    snapshot_db_path: Path,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The index is read first and Mail is asked later. If the number has
    been given to another message in between, that one must not move."""
    _seed_label(fake_mail, snapshot_db_path, ["mine@x"])
    real_run = fake_mail.run

    def renumbered(script: str, **kw: Any) -> str:
        with sqlite3.connect(fake_mail.envelope_db) as conn:
            conn.execute(
                "UPDATE message_global_data SET message_id_header = '<yours@x>' "
                "WHERE message_id_header = '<mine@x>'"
            )
        conn.close()
        return real_run(script, **kw)

    monkeypatch.setattr(applescript, "run_osascript", renumbered)
    result = _run(stub_actions["undo"](label=_OLD_LABEL))
    assert (result["restored"], result["failed"]) == (0, 1)
    assert "another message" in result["errors"][0]
    assert fake_mail.where("yours@x") == [_OLD_LABEL]


# ---------------------------------------------------------------------------
# Proton Bridge shows one message in several mailboxes
# ---------------------------------------------------------------------------


@pytest.fixture
def proton(fake_mail: FakeMail) -> FakeMail:
    """A Proton account. ``shop`` sent three mails: one in the inbox (with a
    label), one already in Trash and one archived. All are in All Mail too."""
    fake_mail.proton = True
    rowids = [
        fake_mail.add("P", box, msg_id)
        for msg_id, boxes in {
            "new@shop": ("INBOX", "Labels/Offers", "All Mail"),
            "binned@shop": ("Trash", "All Mail"),
            "kept@shop": ("Archive", "All Mail"),
        }.items()
        for box in boxes
    ]
    _send_from(fake_mail.envelope_db, "news@shop.example", rowids)
    return fake_mail


def test_proton_mail_is_moved_from_its_folder_only(
    proton: FakeMail,
    stub_actions: dict[str, Callable[..., Any]],
    snapshot_db_path: Path,
    live_mode: None,
) -> None:
    """All Mail and ``Labels/`` only show mail that has its home elsewhere.
    Moving that copy would take mail out of Trash, or move it twice."""
    args = {"verdict": "unsubscribe_and_purge", "sender": "news@shop.example"}
    moved = _run(stub_actions["bulk_action"](**args, apply=True))
    review = f"Folders/{moved['label']}"
    assert (moved["candidates"], moved["moved"], moved["failed"]) == (2, 2, 0)
    assert proton.where("new@shop") == ["All Mail", review, "Labels/Offers"]
    assert proton.where("kept@shop") == ["All Mail", review]
    assert proton.where("binned@shop") == ["All Mail", "Trash"]

    # The copies in All Mail must not come back as new candidates.
    again = _run(stub_actions["bulk_action"](**args))
    assert again["reason"] == "no_candidates"

    undone = _run(stub_actions["undo"](label=moved["label"]))
    assert (undone["restored"], undone["failed"]) == (2, 0)
    assert proton.where("new@shop") == ["All Mail", "INBOX", "Labels/Offers"]
    assert proton.where("kept@shop") == ["All Mail", "Archive"]


def test_a_labels_folder_outside_proton_is_an_ordinary_folder(
    fake_mail: FakeMail,
    stub_actions: dict[str, Callable[..., Any]],
) -> None:
    rowid = fake_mail.add("OTHER", "Labels/Shops", "a@shop")
    _send_from(fake_mail.envelope_db, "news@shop.example", [rowid])
    result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge", sender="news@shop.example"
        )
    )
    assert (result["reason"], result["candidates"]) == ("dry_run", 1)


# ---------------------------------------------------------------------------
# Message-IDs from Mail's index, with the .emlx file as the fallback
# ---------------------------------------------------------------------------

_BULKY = "noreply@bulky.example"


def test_bulk_action_works_without_emlx_files(
    envelope_db: Path,
    snapshot_db_path: Path,
    tmp_path: Path,
    fake_connect: None,
    mock_osascript: list[str],
    live_mode: None,
) -> None:
    """Mail often keeps no local copies. The index alone must be enough to
    move the mail and to journal it for undo."""
    clear_cache()
    index_message_ids(envelope_db, lambda r: f"<rowid-{r}@fixture.example>")
    empty_root = tmp_path / "MailEmpty"
    empty_root.mkdir()

    result = bulk.bulk_action(
        "unsubscribe_and_purge",
        _BULKY,
        apply=True,
        mail_root=empty_root,
        snapshot_db_path=snapshot_db_path,
    )

    assert result.candidates == result.resolvable == result.moved == 50
    assert result.skipped == 0
    assert any('"rowid-' in script for script in mock_osascript)
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        ids = [r[0] for r in conn.execute("SELECT message_id FROM snapshots")]
    assert len(ids) == 50
    assert all(re.fullmatch(r"rowid-\d+@fixture\.example", i) for i in ids)


def test_index_message_ids_skip_the_disk_walk(
    envelope_db: Path,
    tmp_path: Path,
    fake_connect: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only messages the index can't answer for are looked up on disk."""
    index_message_ids(envelope_db, lambda r: f"<idx-{r}@x>" if r % 2 else None)
    asked: list[int] = []

    def _locate(refs: list[tuple[int, str]], **_kw: Any) -> dict[int, Path]:
        asked.extend(rowid for rowid, _url in refs)
        return {}

    monkeypatch.setattr(bulk, "locate_emlx_bulk", _locate)
    result = bulk.bulk_action("unsubscribe_and_purge", _BULKY, mail_root=tmp_path)

    assert result.resolvable == 25
    assert result.skipped == len(asked) == 25
    assert all(rowid % 2 == 0 for rowid in asked)


@pytest.mark.parametrize("stored", [None, "", "not an id", "<a\x01b@evil>"])
def test_unusable_index_message_id_falls_back_to_emlx(
    envelope_db: Path,
    mail_tree: Path,
    fake_connect: None,
    stored: str | None,
) -> None:
    """An empty or malformed value in the index is not trusted."""
    clear_cache()
    index_message_ids(envelope_db, lambda _r: stored)
    with bulk.connect() as conn:
        refs = bulk.messages_for_sender_bulk(conn, _BULKY)
    resolved, unresolved = bulk._resolve_message_ids(refs, mail_root=mail_tree)

    assert unresolved == []
    assert {m for _, m in resolved} == {
        f"rowid-{r.rowid}@fixture.example" for r in refs
    }


def test_index_without_the_header_column_still_uses_emlx(
    envelope_db: Path, mail_tree: Path, fake_connect: None
) -> None:
    """An older Mail layout may have the table but not the column."""
    clear_cache()
    conn = sqlite3.connect(envelope_db)
    conn.execute("CREATE TABLE message_global_data (ROWID INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    result = bulk.bulk_action("unsubscribe_and_purge", _BULKY, mail_root=mail_tree)
    assert result.candidates == result.resolvable == 50


def test_resolved_messages_keep_newest_first_order(
    envelope_db: Path, mail_tree: Path, fake_connect: None
) -> None:
    """Mixing the two sources must not reorder the batch: a partial run
    promises to start with the newest mail."""
    clear_cache()
    index_message_ids(envelope_db, lambda r: f"<idx-{r}@x>" if r % 2 else None)
    with bulk.connect() as conn:
        refs = bulk.messages_for_sender_bulk(conn, _BULKY)
    resolved, _ = bulk._resolve_message_ids(refs, mail_root=mail_tree)
    assert [ref for ref, _ in resolved] == refs


def test_retry_after_a_failed_move_does_not_inflate_the_journal(
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each retry used to add a new ``pending`` row per message, so a count
    that only grew because Mail kept failing looked like progress."""

    def _mail_hangs(script: str, *, timeout: int = 0) -> str:
        if "make new mailbox" in script:
            return "\n"
        raise applescript.AppleScriptError("AppleEvent timed out. (-1712)")

    monkeypatch.setattr(applescript, "run_osascript", _mail_hangs)
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        snapshot.record_move(
            conn,
            snapshot.snapshot_label_for_today(),
            "from-an-earlier-run@x",
            "imap://AAAA-BBBB-CCCC/INBOX",
            dest_account="AAAA-BBBB-CCCC",
            status="pending",
        )
    for _ in range(3):
        with pytest.raises(
            applescript.AppleScriptError, match="confirmed 0 of 50 messages"
        ):
            bulk.bulk_action(
                "unsubscribe_and_purge",
                "noreply@bulky.example",
                apply=True,
                mail_root=mail_tree,
                snapshot_db_path=snapshot_db_path,
            )

    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        [(_label, count, _at, summary)] = snapshot.list_snapshots(conn)
        rows = snapshot.snapshots_for_label(conn, _label, status="pending")
    # The one chunk that was tried, plus the unrelated row.
    tried = applescript.BATCH_SIZE + 1
    assert (count, summary) == (tried, f"unconfirmed={tried}")
    assert "from-an-earlier-run@x" in {r.message_id for r in rows}


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    "folder", ["%5BGmail%5D/Alle%20mails", "%5BGoogle%20Mail%5D/X"]
)
def test_bulk_action_refuses_gmail(
    envelope_db: Path,
    fake_connect: None,
    mail_tree: Path,
    snapshot_db_path: Path,
    live_mode: None,
    mock_osascript: list[str],
    folder: str,
    apply: bool,
) -> None:
    """In Gmail a move only adds a label: Mail says "moved", and the mail stays
    in the inbox. So nothing may move."""
    conn = sqlite3.connect(envelope_db)
    conn.execute(
        "UPDATE mailboxes SET url = ? WHERE ROWID = 1", (f"imap://G/{folder}",)
    )
    conn.commit()
    conn.close()

    r = bulk.bulk_action(
        "unsubscribe_and_purge",
        "noreply@bulky.example",
        apply=apply,
        mail_root=mail_tree,
        snapshot_db_path=snapshot_db_path,
    )
    assert (r.reason, r.applied, r.candidates) == ("gmail_not_supported", False, 50)
    assert mock_osascript == []
    assert not snapshot_db_path.exists()


def test_account_lookup_never_reuses_its_loop_variable() -> None:
    """AppleScript keeps the loop variable after the loop. When the caller's
    variable has the same name, an unknown account ends as the LAST account
    instead of an error, and the review mailbox is created there."""
    for script in (
        applescript.render_ensure_mailbox_script("MCP-Trashed-2026-01-01", "U"),
        applescript.render_script(_GOLDEN_CASES["move_grouped.applescript"]),
    ):
        loop_vars = set(re.findall(r"repeat with (\w+) in accounts", script))
        bound = set(re.findall(r"set (\w+) to missing value", script))
        assert loop_vars and bound
        assert not loop_vars & bound


# ---------------------------------------------------------------------------
# Safety net #5: mail that can't be told from a receipt stays
# ---------------------------------------------------------------------------

SHOP = "shop@mixed.example"


def _seed_shop(envelope_db: Path, mails: list[tuple[str, int | None]]) -> list[str]:
    """Mail from :data:`SHOP` in INBOX, all 60 days old or more, newest first.

    Each is ``(subject, unsubscribe_type)``. Returns their Message-IDs.
    """
    ids = [f"shop{i}@mixed.example" for i in range(len(mails))]
    with sqlite3.connect(envelope_db) as conn:
        sender = conn.execute(
            "INSERT INTO addresses (address) VALUES (?)", (SHOP,)
        ).lastrowid
        for i, (subject, unsubscribe_type) in enumerate(mails):
            conn.execute(
                "INSERT INTO messages (sender, subject, mailbox, global_message_id, "
                "date_received, deleted, flagged, unsubscribe_type) "
                "VALUES (?, ?, 1, ?, strftime('%s','now') - ?, 0, 0, ?)",
                (
                    sender,
                    conn.execute(
                        "INSERT INTO subjects (subject) VALUES (?)", (subject,)
                    ).lastrowid,
                    conn.execute(
                        "INSERT INTO message_global_data (message_id_header) "
                        "VALUES (?)",
                        (f"<{ids[i]}>",),
                    ).lastrowid,
                    (60 + i) * 86_400,
                    unsubscribe_type,
                ),
            )
    conn.close()
    return ids


def test_auto_dispose_leaves_mail_without_an_unsubscribe_link(
    stub_actions: dict[str, Callable[..., Any]],
    envelope_db: Path,
    fake_mail: FakeMail,
    live_mode: None,
) -> None:
    """A subject with no receipt word can still be a receipt."""
    ad, unknown, no_value, receipt = _seed_shop(
        envelope_db,
        [
            ("Ugens tilbud", 1),
            ("Glæd dig, den er på vej", 0),
            ("Vi ses på lørdag", None),
            ("Tak for dit køb", 1),
        ],
    )
    result = _run(
        stub_actions["bulk_action"](
            verdict="keep_subscribed_auto_dispose", sender=SHOP, apply=True
        )
    )
    assert (result["moved"], result["unclear"]) == (1, 2)
    assert fake_mail.where(ad) == [result["label"]]
    for kept in (unknown, no_value, receipt):
        assert fake_mail.where(kept) == ["INBOX"]


@pytest.mark.parametrize(
    "verdict", ["keep_subscribed_auto_dispose", "unsubscribe_and_purge"]
)
def test_sender_stays_when_nothing_can_be_told_apart(
    stub_actions: dict[str, Callable[..., Any]],
    envelope_db: Path,
    fake_mail: FakeMail,
    live_mode: None,
    verdict: str,
) -> None:
    ids = _seed_shop(envelope_db, [("Glæd dig", 0), ("Vi ses på lørdag", None)])
    result = _run(stub_actions["bulk_action"](verdict=verdict, sender=SHOP, apply=True))
    assert result["reason"] == "receipts_not_separable"
    assert (result["applied"], result["moved"], result["unclear"]) == (False, 0, 2)
    assert fake_mail.scripts == []
    assert [fake_mail.where(i) for i in ids] == [["INBOX"], ["INBOX"]]


@pytest.mark.parametrize(
    ("oldest", "reason"),
    [
        (("Faktura 1", 1), "sender_is_protected"),
        (("Vi ses på lørdag", 0), "receipts_not_separable"),
    ],
)
def test_purge_checks_all_the_senders_mail_not_only_the_first_batch(
    stub_actions: dict[str, Callable[..., Any]],
    envelope_db: Path,
    fake_mail: FakeMail,
    live_mode: None,
    oldest: tuple[str, int],
    reason: str,
) -> None:
    _seed_shop(envelope_db, [("Ugens tilbud", 1)] * 5 + [oldest])
    result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge", sender=SHOP, apply=True, max_messages=2
        )
    )
    assert result["reason"] == reason
    assert fake_mail.scripts == []


def test_purge_of_a_clear_newsletter_still_works(
    stub_actions: dict[str, Callable[..., Any]],
    envelope_db: Path,
    fake_mail: FakeMail,
    live_mode: None,
) -> None:
    _seed_shop(envelope_db, [("Ugens tilbud", 1), ("Nyt i butikken", 2)])
    result = _run(
        stub_actions["bulk_action"](
            verdict="unsubscribe_and_purge", sender=SHOP, apply=True
        )
    )
    assert (result["moved"], result["unclear"]) == (2, 0)
