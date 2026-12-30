"""What happens to a ``bulk_action`` label afterwards: undo or sweep.

Both read the label's journal rows, find each message in the review mailbox
through Mail's index, run AppleScript in chunks and mark the rows chunk by
chunk, so an error in a late chunk keeps the earlier ones.

A message that fails keeps its status and only gets a ``reason``. It may
still be in the review mailbox (Mail was busy, IMAP was slow), so the next
``undo`` or ``sweep`` must be able to find it. The callers hold
``MUTATION_LOCK`` around the whole call.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from typing_extensions import TypedDict

from ..mailbox_url import parse_mailbox_url
from . import applescript, bulk, snapshot
from .applescript import Place, Target

MIN_COOLING_DAYS = 7
"""Hard floor on the cooling period. ``cooling_days`` can only RAISE the
wait: a caller (or a misled LLM) passing 0 must NOT be able to dispose a
batch the user moved minutes ago. docs/architecture.md safety net #4. Tests
that need an immediate sweep monkeypatch this to 0 - production never does."""

_IN_REVIEW_MAILBOX = ("moved", "pending")
"""Statuses that may still have a message in the review mailbox. ``pending``
is a pre-journaled move whose confirmation never came."""

NOT_FOUND = (
    "not in the review mailbox: it was moved by hand, never moved, or Mail's "
    "index is not up to date yet"
)


class UndoResult(TypedDict, total=False):
    """JSON shape returned by the ``undo`` tool."""

    label: str
    eligible: int
    restored: int
    failed: int
    reason: str
    failed_message_ids: list[str]
    errors: list[str]
    partial: bool
    remaining: int


class SweepResult(TypedDict, total=False):
    """JSON shape returned by the ``sweep_temp_folder`` tool."""

    label: str
    eligible: int
    deleted: int
    failed: int
    cooling_days: int
    newest_move_age_days: float
    reason: str
    failed_message_ids: list[str]
    errors: list[str]
    partial: bool
    remaining: int


def undo(
    label: str,
    *,
    snapshot_db_path: Path | None = None,
    mail_root: Path | None = None,
) -> UndoResult:
    """Move every message under ``label`` back to its original mailbox."""
    # ``label`` becomes an AppleScript mailbox name. A stray or forged one
    # must never address a real mailbox.
    if not snapshot.is_valid_label(label):
        return {"label": label, "restored": 0, "failed": 0, "reason": "invalid_label"}
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(conn, label, status=_IN_REVIEW_MAILBOX)
    if not rows:
        return {"label": label, "restored": 0, "failed": 0, "reason": "nothing_to_undo"}

    done = _empty_review_mailbox(
        label,
        rows,
        to_trash=False,
        snapshot_db_path=snapshot_db_path,
        mail_root=mail_root,
    )
    out: UndoResult = {
        "label": label,
        "eligible": len(rows),
        "restored": done.moved,
        "failed": len(done.failures),
        "reason": "undone_partial" if done.remaining else "undone",
    }
    _add_details(out, done)
    return out


def sweep(
    label: str,
    cooling_days: int,
    *,
    snapshot_db_path: Path | None = None,
    mail_root: Path | None = None,
) -> SweepResult:
    """Send every message under ``label`` to Trash once it has cooled down."""
    effective_cooling = max(int(cooling_days), MIN_COOLING_DAYS)
    rows: list[snapshot.SnapshotRow] = []
    age = 0.0

    def _refuse(reason: str) -> SweepResult:
        return {
            "label": label,
            "eligible": len(rows),
            "deleted": 0,
            "failed": 0,
            "cooling_days": effective_cooling,
            "newest_move_age_days": round(age, 2),
            "reason": reason,
        }

    if not snapshot.is_valid_label(label):
        return _refuse("invalid_label")
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        rows = snapshot.snapshots_for_label(conn, label, status=_IN_REVIEW_MAILBOX)
        if not rows:
            return _refuse("nothing_to_sweep")
        age = snapshot.newest_move_age_days(conn, label) or 0.0
    if age < effective_cooling:
        return _refuse("cooling_period_not_elapsed")

    done = _empty_review_mailbox(
        label,
        rows,
        to_trash=True,
        snapshot_db_path=snapshot_db_path,
        mail_root=mail_root,
    )
    out: SweepResult = {
        "label": label,
        "eligible": len(rows),
        "deleted": done.moved,
        "failed": len(done.failures),
        "cooling_days": effective_cooling,
        "newest_move_age_days": round(age, 2),
        "reason": "swept_partial" if done.remaining else "swept",
    }
    _add_details(out, done)
    return out


@dataclass(frozen=True)
class _Outcome:
    moved: int
    remaining: int
    """Messages the time budget left for the next call."""
    failures: list[tuple[str, str]]
    """``(message_id, error text)``."""


def _empty_review_mailbox(
    label: str,
    rows: list[snapshot.SnapshotRow],
    *,
    to_trash: bool,
    snapshot_db_path: Path | None,
    mail_root: Path | None,
) -> _Outcome:
    """Move the messages behind ``rows`` home, or to Trash.

    Only messages with a row are touched: the user may have put other mail in
    the review mailbox.
    """
    account = _dest_account(rows, label)
    # A message can get a new number when it moves, so look it up again.
    # Two copies of one message are alike: each row takes one of them.
    found: dict[tuple[str, str], list[int]] = {}
    for mailbox in {row.dest_mailbox or label for row in rows}:
        for ref, message_id in bulk.messages_in_review(
            account, mailbox, mail_root=mail_root
        ):
            found.setdefault((mailbox, message_id), []).append(ref.rowid)

    row_of: dict[Target, int] = {}
    missing: list[snapshot.SnapshotRow] = []
    for row in rows:
        mailbox = row.dest_mailbox or label
        numbers = found.get((mailbox, row.message_id))
        if not numbers:
            missing.append(row)
            continue
        _, _, home = parse_mailbox_url(row.original_mailbox_url)
        dest = None if to_trash else Place(row.original_account, home)
        target = Target(numbers.pop(), row.message_id, Place(account, mailbox), dest)
        row_of[target] = row.id

    status, failed_reason = (
        ("swept", "sweep_failed") if to_trash else ("undone", "undo_failed")
    )

    def on_chunk(chunk: list[Target], result: applescript.BatchResult) -> None:
        done = [row_of[t] for t in chunk if t not in result.errors]
        with snapshot.open_snapshot_db(snapshot_db_path) as conn:
            snapshot.mark_status(conn, done, status)
            snapshot.set_reason(conn, [row_of[t] for t in result.errors], failed_reason)

    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        snapshot.set_reason(conn, [row.id for row in missing], failed_reason)
    batch = applescript.execute(
        list(row_of),
        on_chunk_complete=on_chunk,
        wall_budget_seconds=bulk.WALL_BUDGET_SECONDS,
    )
    return _Outcome(
        moved=batch.moved,
        remaining=len(row_of) - batch.attempted,
        failures=[(t.message_id, text) for t, text in batch.errors.items()]
        + [(row.message_id, NOT_FOUND) for row in missing],
    )


def _add_details(out: UndoResult | SweepResult, done: _Outcome) -> None:
    """Add the optional keys: what failed and why, and what is left."""
    if done.failures:
        out["failed_message_ids"] = [message_id for message_id, _ in done.failures]
        out["errors"] = applescript.sample_errors(text for _, text in done.failures)
    if done.remaining:
        out["partial"] = True
        out["remaining"] = done.remaining


def _dest_account(rows: list[snapshot.SnapshotRow], label: str) -> str:
    """The one account that holds the label's review mailbox.

    ``""`` means top-level / "On My Mac". ``bulk_action`` refuses to mix
    accounts under one label, so a mix means the database was edited by hand
    or that check has a bug.
    """
    accounts = {row.dest_account for row in rows}
    if len(accounts) > 1:
        raise RuntimeError(
            f"snapshot label {label!r} has mixed dest_account values "
            f"{sorted(accounts)!r}. bulk_action never does this, so the "
            "snapshot database needs a manual fix."
        )
    return accounts.pop()
