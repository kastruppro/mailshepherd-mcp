"""Snapshot DB - audit log of every move performed by ``bulk_action``.

Lives at ``~/.config/mailshepherd-mcp/snapshots.db`` by default (override
with ``MAILSHEPHERD_MCP_SNAPSHOT_DB`` or the ``path`` argument). A DB left at
the pre-rename ``~/.config/apple-mail-mcp/`` location is still used when
no new one exists, so older labels stay undoable. One row
per (label, message_id) capturing the original mailbox URL so
:func:`tools.actions.undo` can restore it.

Schema
------

::

    snapshots(
      id INTEGER PRIMARY KEY,
      label TEXT NOT NULL,           -- "MCP-Trashed-2026-05-17"
      message_id TEXT NOT NULL,      -- RFC 5322 Message-ID
      original_mailbox_url TEXT NOT NULL,
      original_account TEXT NOT NULL,
      dest_mailbox TEXT NOT NULL,
      dest_account TEXT NOT NULL,    -- account-UUID hosting dest_mailbox
      moved_at TEXT NOT NULL,        -- ISO 8601 UTC
      status TEXT NOT NULL,          -- pending | moved | undone | swept | failed
      reason TEXT NOT NULL DEFAULT ''
    )

The DB is intentionally separate from Apple Mail's own SQLite - we
must never write to ``~/Library/Mail`` (it would corrupt the Envelope
Index and Mail's caches).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .. import env

DEFAULT_SNAPSHOT_DB = Path.home() / ".config" / "mailshepherd-mcp" / "snapshots.db"
"""Default snapshot DB location. Override with
``MAILSHEPHERD_MCP_SNAPSHOT_DB`` env var or by passing ``path``."""

LEGACY_SNAPSHOT_DB = Path.home() / ".config" / "apple-mail-mcp" / "snapshots.db"
"""Pre-rename location. Used only while no DB exists at the new default."""

LABEL_PREFIX = "MCP-Trashed-"
LABEL_RE = re.compile(
    rf"^{re.escape(LABEL_PREFIX)}\d{{4}}-\d{{2}}-\d{{2}}(?:-[A-Za-z0-9]+)?$"
)
"""``MCP-Trashed-YYYY-MM-DD`` (optionally ``-<suffix>``) - the only
mailbox-name shapes sweep operates on. The optional alphanumeric suffix
lets a caller disambiguate two per-account ``bulk_action`` runs on the
same day (e.g. ``MCP-Trashed-2026-05-17-proton``); see the project
docs/architecture.md caveat on mixed ``dest_account``. Hard guard against
accidentally deleting from real mailboxes if a caller passes a bogus
label."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    message_id TEXT NOT NULL,
    original_mailbox_url TEXT NOT NULL,
    original_account TEXT NOT NULL DEFAULT '',
    dest_mailbox TEXT NOT NULL DEFAULT '',
    dest_account TEXT NOT NULL DEFAULT '',
    moved_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'moved',
    reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_snapshots_label ON snapshots(label);
CREATE INDEX IF NOT EXISTS idx_snapshots_status ON snapshots(label, status);
CREATE INDEX IF NOT EXISTS idx_snapshots_msgid ON snapshots(message_id);
"""


@dataclass(frozen=True)
class SnapshotRow:
    """One audit row. Returned by :func:`snapshots_for_label`."""

    id: int
    label: str
    message_id: str
    original_mailbox_url: str
    original_account: str
    dest_mailbox: str
    dest_account: str
    moved_at: str
    status: str
    reason: str


def _resolve_db_path(path: Path | None) -> Path:
    """Pick the snapshot DB path with env-var override.

    Order: explicit ``path`` arg > ``MAILSHEPHERD_MCP_SNAPSHOT_DB`` env var >
    :data:`DEFAULT_SNAPSHOT_DB` (or :data:`LEGACY_SNAPSHOT_DB` while only
    the legacy file exists). The parent directory is created on demand so
    the very first ``bulk_action`` doesn't crash with
    ``FileNotFoundError`` when ``~/.config/mailshepherd-mcp/`` is missing.
    """
    if path is not None:
        chosen = Path(path)
    else:
        override = env.get("SNAPSHOT_DB")
        if override:
            chosen = Path(override).expanduser()
        elif not DEFAULT_SNAPSHOT_DB.exists() and LEGACY_SNAPSHOT_DB.exists():
            chosen = LEGACY_SNAPSHOT_DB
        else:
            chosen = DEFAULT_SNAPSHOT_DB
    chosen.parent.mkdir(parents=True, exist_ok=True)
    return chosen


@contextmanager
def open_snapshot_db(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open (and initialise on first use) the snapshot DB.

    Usage::

        with open_snapshot_db() as conn:
            record_move(conn, label, msg_id, url, account, dest)

    The schema is idempotent - repeated opens are cheap and safe. The
    context manager commits on exit unless an exception propagates.
    """
    db_path = _resolve_db_path(path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        # Apply pragmas BEFORE schema init so the schema-create
        # transaction runs under WAL too.
        # ``journal_mode=WAL`` - concurrent readers don't block a writer.
        # ``synchronous=NORMAL`` - under WAL, defers fsync from
        #   per-commit to per-checkpoint; still durable against
        #   application crashes, loses only a transaction-or-two on OS
        #   crash. (FULL would fsync per commit; the perf win at
        #   NORMAL is substantial for snapshot-write workloads.)
        # ``busy_timeout=5000`` - SQLite waits up to 5s before raising
        #   ``database is locked``; absorbs the brief writer-slot
        #   contention when two write-side calls (e.g. ``bulk_action``
        #   racing ``sweep`` or two parallel ``bulk_action``s) compete.
        #   WAL already lets readers proceed alongside a writer, so
        #   ``list_snapshots`` mid-bulk_action is unaffected.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        # Schema init / migration. ``user_version`` tracks the in-DB
        # schema generation so we only run DDL when we must, but the
        # migration is written to be FULLY idempotent rather than
        # branch-per-version:
        #   2 → current, nothing to do.
        #   <2 → run the idempotent ``_SCHEMA`` (CREATE … IF NOT EXISTS)
        #        then ensure the ``dest_account`` column exists.
        # Folding the 0 and 1 branches together closes a gap (review): a DB sitting at ``user_version == 0`` that ALREADY has a
        # pre-``dest_account`` ``snapshots`` table would skip the
        # ``CREATE TABLE IF NOT EXISTS`` AND never reach the v1-only ALTER,
        # leaving ``dest_account`` permanently missing. Now any pre-v2 DB
        # gets the column-presence check unconditionally.
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        SCHEMA_VERSION = 2
        if current < SCHEMA_VERSION:
            # Idempotent: creates the table+indexes (with dest_account) on a
            # fresh DB, no-op on an existing one thanks to IF NOT EXISTS.
            conn.executescript(_SCHEMA)
            # Backfill the column for any legacy table that predates it.
            # Probe table_info first so the migration is idempotent; a prior
            # run could have ALTERed then crashed BEFORE committing
            # ``user_version = 2``, leaving (version <2 + column present).
            # A blind ALTER would raise "duplicate column name" and wedge
            # every future open. ALTER … ADD COLUMN is atomic and fast
            # (SQLite stores the default in metadata, no row rewrite).
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(snapshots)")}
            if "dest_account" not in cols:
                try:
                    conn.execute(
                        "ALTER TABLE snapshots "
                        "ADD COLUMN dest_account TEXT NOT NULL DEFAULT ''"
                    )
                except sqlite3.OperationalError as exc:
                    # A concurrent opener (e.g. ``list_snapshots``, which
                    # does NOT hold the mutation lock) can win the
                    # probe-then-ALTER race and add the column between our
                    # table_info read and this ALTER, yielding "duplicate
                    # column name". That's the desired end state, so treat
                    # it as success; re-raise anything else.
                    if "duplicate column name" not in str(exc).lower():
                        raise
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        # else: current == 2 (or newer), fully up to date.
        yield conn
        conn.commit()
    finally:
        conn.close()


def snapshot_label_for_today(prefix: str = LABEL_PREFIX) -> str:
    """``MCP-Trashed-YYYY-MM-DD`` for today (UTC).

    The date suffix keeps daily batches segregated so ``undo`` and
    ``sweep_temp_folder`` can act on one day at a time without
    accidentally restoring/deleting a different day's work.
    """
    today = datetime.now(tz=UTC).date().isoformat()
    return f"{prefix}{today}"


def is_valid_label(label: str) -> bool:
    """``True`` iff ``label`` matches the ``MCP-Trashed-YYYY-MM-DD`` shape.

    Sweep refuses to operate on anything that fails this check - the
    last guard against an LLM-generated string accidentally pointing at
    a real mailbox like ``INBOX`` or ``Archive``.
    """
    return bool(LABEL_RE.match(label))


def record_move(
    conn: sqlite3.Connection,
    label: str,
    message_id: str,
    original_mailbox_url: str,
    *,
    original_account: str = "",
    dest_mailbox: str = "",
    dest_account: str = "",
    status: str = "moved",
    reason: str = "",
) -> int:
    """Insert one audit row. Returns the new row id.

    ``status`` is normally ``"moved"`` for successful moves but
    ``bulk_action`` also records ``"failed"`` rows so a later
    investigation can see which message-ids Mail.app couldn't find.

    ``dest_account`` is the account-UUID hosting ``dest_mailbox``
    (empty for top-level "On My Mac" labels). Required so
    ``undo`` and ``sweep`` can address the temp mailbox via the
    right account days later.
    """
    now = datetime.now(tz=UTC).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO snapshots ("
        "  label, message_id, original_mailbox_url,"
        "  original_account, dest_mailbox, dest_account,"
        "  moved_at, status, reason"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            label,
            message_id,
            original_mailbox_url,
            original_account,
            dest_mailbox,
            dest_account,
            now,
            status,
            reason,
        ),
    )
    return int(cur.lastrowid or 0)


def drop_pending(
    conn: sqlite3.Connection, label: str, moves: list[tuple[str, str]]
) -> None:
    """Forget ``pending`` rows for ``(message_id, original_mailbox_url)`` pairs
    that are about to be journaled again. They come from an earlier try that
    failed; the message is still in its old mailbox, so the new row replaces
    them."""
    conn.executemany(
        "DELETE FROM snapshots WHERE label = ? AND message_id = ?"
        " AND original_mailbox_url = ? AND status = 'pending'",
        [(label, message_id, url) for message_id, url in moves],
    )


def list_snapshots(
    conn: sqlite3.Connection,
    *,
    limit: int = 50,
) -> list[tuple[str, int, str, str]]:
    """List recent snapshot labels with their counts.

    Returns ``(label, count, latest_moved_at, status_summary)`` tuples,
    newest label first. ``status_summary`` is a comma-separated
    ``"moved=N,undone=M,..."`` so the LLM can see at a glance whether
    a label is still in the review mailbox, already undone, or has been
    swept. ``pending`` rows are called ``unconfirmed`` here: readers took
    "pending" for a move in progress.
    """
    rows = conn.execute(
        "SELECT label, status, COUNT(*) AS n, MAX(moved_at) AS last_at"
        " FROM snapshots GROUP BY label, status ORDER BY last_at DESC"
    ).fetchall()

    # Re-aggregate by label so the result is one row per label.
    by_label: dict[str, dict[str, object]] = {}
    for r in rows:
        b = by_label.setdefault(
            r["label"],
            {"count": 0, "last_at": "", "statuses": {}},
        )
        b["count"] = int(b["count"]) + int(r["n"])  # type: ignore[arg-type]
        last_at = str(b["last_at"])
        if r["last_at"] and r["last_at"] > last_at:
            b["last_at"] = r["last_at"]
        statuses = b["statuses"]  # type: ignore[assignment]
        statuses[r["status"]] = int(r["n"])  # type: ignore[index]

    out: list[tuple[str, int, str, str]] = []
    for label, b in by_label.items():
        statuses = b["statuses"]  # type: ignore[assignment]
        if "pending" in statuses:  # type: ignore[operator]
            statuses["unconfirmed"] = statuses.pop("pending")  # type: ignore[attr-defined, index]
        summary = ",".join(f"{k}={v}" for k, v in sorted(statuses.items()))  # type: ignore[attr-defined]
        out.append((label, int(b["count"]), str(b["last_at"]), summary))
    out.sort(key=lambda t: t[2], reverse=True)
    return out[:limit]


def snapshots_for_label(
    conn: sqlite3.Connection,
    label: str,
    *,
    status: str | tuple[str, ...] | None = "moved",
) -> list[SnapshotRow]:
    """Return audit rows for ``label``.

    Filter on ``status`` so undo doesn't re-restore an already-restored
    message and sweep doesn't double-delete. ``status`` may be:

    * a single status string (default ``"moved"``),
    * a tuple of statuses (e.g. ``("moved", "pending")`` so undo/sweep
      also recover pre-journaled rows whose post-move callback died -
      review A), matched with ``IN (...)``, or
    * ``None`` to see every row regardless of state.
    """
    if status is None:
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE label = ? ORDER BY id",
            (label,),
        ).fetchall()
    elif isinstance(status, tuple):
        if not status:
            return []
        placeholders = ",".join("?" * len(status))
        rows = conn.execute(
            f"SELECT * FROM snapshots WHERE label = ? AND status IN ({placeholders})"
            " ORDER BY id",
            (label, *status),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE label = ? AND status = ? ORDER BY id",
            (label, status),
        ).fetchall()
    return [_row_to_snapshot(r) for r in rows]


def dest_accounts_for_label(conn: sqlite3.Connection, label: str) -> set[str]:
    """Distinct ``dest_account`` values already recorded under ``label``.

    Used by ``bulk_action`` before it reuses a label: a label's temp
    ``MCP-Trashed-…`` mailbox must live in exactly ONE account so
    ``undo``/``sweep`` can address it later. If this returns a non-empty
    set that doesn't equal ``{new_dest_account}`` the caller must refuse
    (``reason="label_account_conflict"``) rather than silently mixing two
    accounts' rows under one label - the failure mode the project
    docs/architecture.md warns about for same-day per-account runs.

    Returns the empty set for an unused label (no rows yet). Rows of any
    status count: a half-swept label still owns its account.
    """
    rows = conn.execute(
        "SELECT DISTINCT dest_account FROM snapshots WHERE label = ?",
        (label,),
    ).fetchall()
    return {str(r["dest_account"]) for r in rows}


def _row_to_snapshot(r: sqlite3.Row) -> SnapshotRow:
    return SnapshotRow(
        id=int(r["id"]),
        label=str(r["label"]),
        message_id=str(r["message_id"]),
        original_mailbox_url=str(r["original_mailbox_url"]),
        original_account=str(r["original_account"]),
        dest_mailbox=str(r["dest_mailbox"]),
        dest_account=str(r["dest_account"]),
        moved_at=str(r["moved_at"]),
        status=str(r["status"]),
        reason=str(r["reason"]),
    )


def mark_status(
    conn: sqlite3.Connection, ids: list[int], status: str, reason: str = ""
) -> None:
    """Bulk-update ``status`` on a list of snapshot row ids.

    Used by ``undo`` (→ ``"undone"``) and ``sweep_temp_folder`` (→
    ``"swept"``). Empty ``ids`` is a no-op.
    """
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE snapshots SET status = ?, reason = ? WHERE id IN ({placeholders})",
        [status, reason, *ids],
    )


def set_reason(conn: sqlite3.Connection, ids: list[int], reason: str) -> None:
    """Note why a row failed without changing its ``status``.

    The message may still be in the review mailbox, so the row must stay
    visible to the next ``undo`` or ``sweep``. Empty ``ids`` is a no-op.
    """
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE snapshots SET reason = ? WHERE id IN ({placeholders})",
        [reason, *ids],
    )


def newest_move_age_days(conn: sqlite3.Connection, label: str) -> float | None:
    """How many days ago was the *newest* still-in-temp row for ``label``?

    Counts both ``moved`` and ``pending`` rows (a ``pending`` row is a
    pre-journaled move whose post-move callback didn't complete - its
    message may still be in the temp mailbox, so it must observe the same
    cooling period). Returns ``None`` if there are no such rows. Sweep
    refuses to dispose until this exceeds its cooling period.

    MAX, not MIN: sweep disposes the whole label, so the cooling period
    must hold for the most recent move. With MIN, re-using a label whose
    first move is old would let messages moved minutes ago go straight
    to Trash. Review 2026-10-14.
    """
    row = conn.execute(
        "SELECT MAX(moved_at) AS last_at FROM snapshots"
        " WHERE label = ? AND status IN ('moved', 'pending')",
        (label,),
    ).fetchone()
    if not row or not row["last_at"]:
        return None
    last = datetime.fromisoformat(str(row["last_at"]))
    if last.tzinfo is None:
        # Legacy rows from earlier server versions used naive ISO
        # strings. Treat as UTC so the subtraction below doesn't raise
        # ``TypeError: can't subtract offset-naive and offset-aware``.
        last = last.replace(tzinfo=UTC)
    now = datetime.now(tz=UTC)
    return (now - last).total_seconds() / 86400.0
