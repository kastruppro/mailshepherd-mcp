"""Orchestrate one bulk-action verdict end-to-end.

Pipeline
--------

1. **Resolve candidates** - DB query via
   :func:`db.queries.messages_for_sender_bulk` produces
   :class:`db.queries.MessageRef` rows (rowid + mailbox URL + subject
   classification).
2. **Resolve Message-IDs** - take the RFC 5322 ``Message-ID`` from the
   index. Where the index has none, open the candidate's ``.emlx`` and read
   the header. Candidates without a Message-ID are dropped (the script
   could not check that it has the right message, and undo not find it).
3. **Dry-run guard** - when ``apply=False`` (the default) return the
   counts without ever calling :mod:`actions.applescript`.
4. **Execute move** - create the temp mailbox if needed, then
   :func:`actions.applescript.execute`.
5. **Record snapshots** - one audit row per moved message into the
   snapshot DB, plus one ``"failed"`` row per failure for diagnosis.

The dispatch table:

* ``protect`` / ``active`` → no-op, ``reason="verdict_is_noop"``.
* ``unsubscribe_and_purge`` → move every (non-flagged) message from
  the sender into today's ``MCP-Trashed-YYYY-MM-DD``. Refused unless all of
  them are clear newsletters.
* ``keep_subscribed_auto_dispose`` → move only the clear newsletters
  older than ``auto_dispose_days`` (default 30). The rest stays put.

A clear newsletter has an unsubscribe link and no receipt word in its subject.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from ..classify.patterns import is_protected_subject
from ..db import connect
from ..db.queries import MessageRef, messages_for_sender_bulk, messages_in_mailbox
from ..emlx.locator import EmlxNotFoundError, locate_emlx_bulk
from ..emlx.parser import EmlxParseError, parse_emlx_headers
from . import applescript, snapshot
from .applescript import Place, Target

logger = logging.getLogger(__name__)

DEFAULT_AUTO_DISPOSE_DAYS = 30
"""For ``keep_subscribed_auto_dispose``: never touch marketing newer
than this. Gives the user a month to spot anything we shouldn't have
disposed of."""

WALL_BUDGET_SECONDS = 45.0
"""Time for the AppleScript part of one tool call. A new chunk starts only
if it is likely to finish inside it, so a call normally returns before the
usual 60 s client timeout. When time runs out the result says
``partial=True`` and ``remaining=N``, and the LLM calls again."""

_GMAIL_PREFIXES = ("[Gmail]/", "[Google Mail]/")
"""Gmail's own folders. The part in brackets is the same in every language."""

_NOOP_VERDICTS = frozenset({"protect", "active"})
_MOVE_VERDICTS = frozenset({"unsubscribe_and_purge", "keep_subscribed_auto_dispose"})


@dataclass(frozen=True)
class BulkActionResult:
    """End-to-end report from one ``bulk_action`` call.

    All counts are integers so the MCP wrapper can serialise this as a
    dict for the LLM with ~50 tokens of cost. ``applied=False`` always
    means no subprocess fired - the LLM should treat the result as a
    preview, never a completed action.
    """

    verdict: str
    sender: str
    label: str
    dest_mailbox: str
    candidates: int
    """Messages selected by the DB query."""
    resolvable: int
    """Subset of ``candidates`` with a usable Message-ID, from the index or
    from the ``.emlx`` file."""
    moved: int
    failed: int
    skipped: int
    """Candidates dropped before AppleScript ran: no usable Message-ID in
    the index, and no readable ``.emlx`` that has one."""
    applied: bool
    unclear: int = 0
    """Messages left alone because they can't be told from a receipt: no
    receipt word in the subject, but no unsubscribe link either."""
    reason: str = ""
    """Free-form one-line explanation. Always populated for no-ops."""
    failed_message_ids: list[str] | None = None
    errors: list[str] | None = None
    """Why messages failed, in Mail's own words. A few different texts."""
    partial: bool = False
    """``True`` when the wall-clock budget cut the executor short. The
    caller should re-invoke ``bulk_action`` with the same sender to
    process the remainder. ``remaining`` reports how many resolvable
    candidates were NOT attempted."""
    remaining: int = 0
    """Count of resolved candidates the executor did not attempt
    because the wall-clock budget expired. ``0`` on full completion."""

    source_account: str | None = None
    """The account-UUID the operation targeted. ``None`` for the
    ``no_candidates`` / dry-run / noop / multi-account-refused cases.
    Empty string ``""`` means top-level / "On My Mac"."""

    accounts: list[dict[str, object]] | None = None
    """Populated only when ``reason == "multiple_source_accounts"``.
    Each dict has ``uuid: str`` and ``candidate_count: int`` so the
    LLM can ask the user which account to operate on."""


def bulk_action(
    policy_verdict: str,
    sender: str,
    *,
    apply: bool = False,
    max_messages: int | None = None,
    auto_dispose_days: int = DEFAULT_AUTO_DISPOSE_DAYS,
    mailbox: str | None = None,
    label: str | None = None,
    source_account: str | None = None,
    snapshot_db_path: Path | None = None,
    mail_root: Path | None = None,
) -> BulkActionResult:
    """Run one verdict end-to-end for ``sender``.

    Args:
        policy_verdict: One of ``protect`` / ``active`` /
            ``unsubscribe_and_purge`` / ``keep_subscribed_auto_dispose``.
            Anything else raises ``ValueError``.
        sender: Email address (case-insensitive).
        apply: ``False`` (default) = dry-run, no subprocess. ``True`` =
            actually call ``osascript``. Even with ``apply=True`` a write
            permission must be granted (see :mod:`mailshepherd_mcp.permissions`)
            or the subprocess wrapper raises.
        max_messages: Cap on candidates. ``None`` = unbounded. Pass a
            small number for an exploratory first run.
        auto_dispose_days: Grace period for the
            ``keep_subscribed_auto_dispose`` verdict.
        mailbox: Mailbox scope for the DB query. ``None`` spans every
            mailbox.
        label: Override the dest mailbox name. Defaults to today's
            ``MCP-Trashed-YYYY-MM-DD``.
        source_account: If given, scope the candidate query to this
            account-UUID AND use it as the destination account for the
            temp mailbox. ``None`` (default) means auto-detect: if all
            candidates share one account, use it; if they span
            multiple, refuse with ``reason="multiple_source_accounts"``
            and return the per-account counts so the LLM can prompt
            the user.
        snapshot_db_path: Override the snapshot DB location (for tests).
        mail_root: Override the auto-detected ``~/Library/Mail/V*``
            (for tests).

    Returns:
        :class:`BulkActionResult`.
    """
    if policy_verdict in _NOOP_VERDICTS:
        return BulkActionResult(
            verdict=policy_verdict,
            sender=sender,
            label="",
            dest_mailbox="",
            candidates=0,
            resolvable=0,
            moved=0,
            failed=0,
            skipped=0,
            applied=False,
            reason="verdict_is_noop",
        )
    if policy_verdict not in _MOVE_VERDICTS:
        raise ValueError(
            f"unknown verdict {policy_verdict!r}; "
            f"expected one of {_NOOP_VERDICTS | _MOVE_VERDICTS}"
        )

    label = label or snapshot.snapshot_label_for_today()

    # Every early return below is a preview or a refusal: applied=False
    # with no messages moved (moved=failed=0) into ``label``. This helper
    # centralises that boilerplate so each return states only what
    # differs - the reason plus whatever counts are known at that point.
    def _preview(
        reason: str,
        *,
        candidates: int = 0,
        resolvable: int = 0,
        skipped: int = 0,
        source_account: str | None = None,
        accounts: list[dict[str, object]] | None = None,
        unclear: int = 0,
    ) -> BulkActionResult:
        return BulkActionResult(
            verdict=policy_verdict,
            sender=sender,
            label=label,
            dest_mailbox=label,
            candidates=candidates,
            resolvable=resolvable,
            moved=0,
            failed=0,
            skipped=skipped,
            applied=False,
            unclear=unclear,
            reason=reason,
            source_account=source_account,
            accounts=accounts,
        )

    # Validate the dest-mailbox label up front. A bogus label
    # (e.g. an LLM passing "INBOX" or "Archive") must NEVER reach
    # ensure_mailbox_exists / execute - sweep_temp_folder later
    # disposes (to Trash) from whatever mailbox a label names, and
    # is_valid_label is the guard that keeps that pointed at our own
    # MCP-Trashed-* mailboxes only.
    if not snapshot.is_valid_label(label):
        return _preview("invalid_label")

    refs = _select_candidates(
        policy_verdict=policy_verdict,
        sender=sender,
        auto_dispose_days=auto_dispose_days,
        mailbox=mailbox,
        source_account=source_account,
    )
    if not refs:
        return _preview("no_candidates")

    # Safety net #5, first half: a subject we don't know proves nothing, so
    # auto-dispose moves a message only when it has an unsubscribe link too.
    unclear = sum(not ref.has_unsubscribe for ref in refs)
    if policy_verdict == "keep_subscribed_auto_dispose":
        if unclear == len(refs):
            return _preview(
                "receipts_not_separable", candidates=len(refs), unclear=unclear
            )
        refs = [ref for ref in refs if ref.has_unsubscribe]

    # Resolve the target account from the raw DB refs BEFORE any
    # per-message .emlx disk walk. The account-UUID
    # (multi-account refusal) and the subject (protect guard) are both
    # DB fields - deciding a refusal here avoids parsing hundreds of
    # .emlx files we'd only throw away, and lets the dry-run report the
    # resolved source_account. With explicit ``source_account``
    # the candidate query was already scoped; with ``None`` we
    # auto-detect, refusing with reason="multiple_source_accounts" when
    # candidates span >1 account so the LLM can ask which to operate on.
    resolved_source, accounts_list = _resolve_source_account(refs, source_account)
    if resolved_source is None:
        return _preview(
            "multiple_source_accounts",
            candidates=len(refs),
            accounts=accounts_list,
        )

    # Safety net #9: in Gmail a move only adds a label. Mail reports success,
    # but the mail stays in the inbox, and undo leaves the new label on.
    if any(ref.mailbox_name.startswith(_GMAIL_PREFIXES) for ref in refs):
        return _preview(
            "gmail_not_supported",
            candidates=len(refs),
            source_account=resolved_source,
        )

    # Safety net #5, second half: a purge takes everything, so one receipt, or
    # one message that could be one, stops it. ``refs`` is still all of the
    # sender's mail here: a receipt must count even when ``max_messages``
    # would keep it out of this batch.
    if policy_verdict == "unsubscribe_and_purge":
        if any(is_protected_subject(ref.subject) for ref in refs):
            return _preview("sender_is_protected", candidates=len(refs))
        if unclear:
            return _preview(
                "receipts_not_separable",
                candidates=len(refs),
                unclear=unclear,
                source_account=resolved_source,
            )

    refs = refs[:max_messages]

    resolved, unresolved = _resolve_message_ids(refs, mail_root=mail_root)
    skipped = len(unresolved)
    if not resolved:
        return _preview(
            "no_resolvable_message_ids",
            candidates=len(refs),
            skipped=skipped,
            unclear=unclear,
        )

    if not apply:
        return _preview(
            "dry_run",
            candidates=len(refs),
            resolvable=len(resolved),
            skipped=skipped,
            unclear=unclear,
            source_account=resolved_source,
        )

    # A label's temp mailbox must live in exactly ONE account so
    # ``undo`` / ``sweep`` can address it via the right account days
    # later. If the same label already carries rows under a different
    # dest_account (e.g. a same-day per-account run that forgot to pass a
    # distinct ``label=``), refuse rather than silently mixing - the
    # mixed-dest_account failure docs/architecture.md warns about.
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        conflicting_dests = snapshot.dest_accounts_for_label(conn, label) - {
            resolved_source
        }
    if conflicting_dests:
        return _preview(
            "label_account_conflict",
            candidates=len(refs),
            resolvable=len(resolved),
            skipped=skipped,
        )

    # Live path. ``ensure_mailbox_exists`` + ``execute`` both
    # go through the write gate in ``run_osascript``; the
    # AppleScriptError it raises without a write permission propagates
    # up to the caller with a clear message.
    #
    # ``ensure_mailbox_exists`` returns the RESOLVED mailbox path: for
    # Proton-Bridge-style accounts a top-level create is silently
    # refused and the temp mailbox materialises as ``Folders/<label>``
    # instead (see ``applescript.FOLDER_NAMESPACE``). The move and the
    # snapshot rows must use that resolved path - the label itself
    # stays the clean ``MCP-Trashed-YYYY-MM-DD`` key for bookkeeping.
    # ``or label`` guards against a monkeypatched/None return in tests.
    dest_mbox = (
        applescript.ensure_mailbox_exists(label, account=resolved_source or None)
        or label
    )
    dest = Place(resolved_source, dest_mbox)
    targets = [
        Target(
            ref.rowid,
            msg_id,
            Place(ref.mailbox_account_uuid, ref.mailbox_name),
            dest,
        )
        for ref, msg_id in resolved
    ]
    urls = {ref.rowid: ref.mailbox_url for ref, _ in resolved}
    # Message number -> its ``pending`` journal row, written before the move
    # and flipped to ``moved``/``failed`` after it.
    row_ids: dict[int, int] = {}

    def on_chunk_start(chunk: list[Target]) -> None:
        # A raise here aborts before the move - nothing moves without a row.
        _prejournal_chunk_rows(
            verdict=policy_verdict,
            label=label,
            chunk=chunk,
            urls=urls,
            snapshot_db_path=snapshot_db_path,
            row_ids=row_ids,
        )

    def on_chunk(chunk: list[Target], result: applescript.BatchResult) -> None:
        _mark_chunk_rows(
            verdict=policy_verdict,
            chunk=chunk,
            result=result,
            snapshot_db_path=snapshot_db_path,
            row_ids=row_ids,
        )

    batch = applescript.execute(
        targets,
        on_chunk_start=on_chunk_start,
        on_chunk_complete=on_chunk,
        wall_budget_seconds=WALL_BUDGET_SECONDS,
    )

    remaining = len(targets) - batch.attempted

    return BulkActionResult(
        verdict=policy_verdict,
        sender=sender,
        label=label,
        dest_mailbox=dest_mbox,
        candidates=len(refs),
        resolvable=len(resolved),
        moved=batch.moved,
        failed=batch.failed,
        skipped=skipped,
        applied=True,
        unclear=unclear,
        reason="applied_partial" if remaining else "applied",
        failed_message_ids=[t.message_id for t in batch.errors] or None,
        errors=applescript.sample_errors(batch.errors.values()) or None,
        partial=remaining > 0,
        remaining=remaining,
        source_account=resolved_source,
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _resolve_source_account(
    refs: list[MessageRef],
    explicit: str | None,
) -> tuple[str | None, list[dict[str, object]] | None]:
    """Return ``(source_account, accounts_for_refusal)``.

    Operates on raw DB ``refs`` (the ``mailbox_account_uuid`` is a DB
    field) so ``bulk_action`` can decide a multi-account refusal BEFORE
    the .emlx disk walk.

    Semantics:

    * ``explicit`` given (non-None) → returns ``(explicit, None)``.
      Caller used the explicit override; we trust it. The candidate
      query was already scoped via ``account_uuid=explicit``.
    * ``explicit=None``, all refs share one ``mailbox_account_uuid`` →
      returns that UUID and ``None``. Auto-detect succeeded.
    * ``explicit=None``, multiple distinct UUIDs → returns
      ``(None, accounts_list)`` where each entry is
      ``{"uuid": str, "candidate_count": int}`` sorted by count
      descending. Caller must refuse with
      ``reason="multiple_source_accounts"``.
    """
    if explicit is not None:
        return (explicit, None)

    by_acct: dict[str, int] = {}
    for ref in refs:
        by_acct[ref.mailbox_account_uuid] = by_acct.get(ref.mailbox_account_uuid, 0) + 1
    if len(by_acct) <= 1:
        sole = next(iter(by_acct), "")
        return (sole, None)
    accounts = [
        {"uuid": uuid, "candidate_count": count}
        for uuid, count in sorted(by_acct.items(), key=lambda kv: -kv[1])
    ]
    return (None, accounts)


def _select_candidates(
    *,
    policy_verdict: str,
    sender: str,
    auto_dispose_days: int,
    mailbox: str | None,
    source_account: str | None,
) -> list[MessageRef]:
    """All the messages the verdict is about, before the guards and before
    ``max_messages``. Flagged mail is never picked."""
    auto_dispose = policy_verdict == "keep_subscribed_auto_dispose"
    with connect() as conn:
        return messages_for_sender_bulk(
            conn,
            sender,
            mailbox=mailbox,
            older_than_days=auto_dispose_days if auto_dispose else None,
            uncategorised_only=auto_dispose,
            account_uuid=source_account,
        )


def _resolve_message_ids(
    refs: list[MessageRef],
    *,
    mail_root: Path | None = None,
) -> tuple[list[tuple[MessageRef, str]], list[MessageRef]]:
    """Find each ref's RFC 5322 ``Message-ID``.

    The value from the index comes first: Mail often keeps no ``.emlx`` for
    a message. The file is only opened when the index has no usable value.

    Returns ``(resolved, unresolved)``, both in the order of ``refs``.
    Failures (file missing, parse error, missing header) land in
    ``unresolved`` and are counted as ``skipped`` in the final result -
    they don't fail the whole batch.

    Uses :func:`locate_emlx_bulk` so each mailbox subtree is walked
    exactly once regardless of candidate count. On a 700-message bulk
    action this turns a 4-minute resolver into a ~1-second resolver -
    without it the MCP client times out before the dry-run returns.

    **No Message-ID deduplication.** Two copies of one message have their own
    number, so each is moved and journaled by itself, and undo brings each
    back to its own mailbox.
    """
    from_index = {ref.rowid: _extract_message_id(ref.message_id) for ref in refs}
    missing = [(r.rowid, r.mailbox_url) for r in refs if not from_index[r.rowid]]
    paths = locate_emlx_bulk(missing, mail_root=mail_root) if missing else {}

    resolved: list[tuple[MessageRef, str]] = []
    unresolved: list[MessageRef] = []
    for ref in refs:
        if msg_id := from_index[ref.rowid]:
            resolved.append((ref, msg_id))
            continue
        path = paths.get(ref.rowid)
        if path is None:
            logger.debug("skip rowid=%s: no .emlx found", ref.rowid)
            unresolved.append(ref)
            continue
        try:
            # ``header_only`` - bulk only needs the Message-ID header,
            # never the body. Saves potentially hundreds of MB of I/O
            # per ``bulk_action`` on big newsletters.
            parsed = parse_emlx_headers(path, header_only=True)
        except (EmlxNotFoundError, EmlxParseError, OSError) as e:
            logger.debug("skip rowid=%s: %s", ref.rowid, e)
            unresolved.append(ref)
            continue
        msg_id = _extract_message_id(parsed.headers.get("message-id", ""))
        if not msg_id:
            unresolved.append(ref)
            continue
        resolved.append((ref, msg_id))

    return resolved, unresolved


def _extract_message_id(raw: str) -> str:
    """Pull the Message-ID out of the header value.

    RFC 5322 Message-IDs look like ``<random-bytes@domain>``. Some
    senders forget the brackets, in which case we accept the bare
    value as long as it contains an ``@``. Returns ``""`` on
    anything we can't parse.

    Edge cases handled:

    * ``"<<id@x>>"`` - nested brackets are stripped iteratively. Some
      mailing-list software double-wraps the header.
    * ``"<a@x> <b@x>"`` - when more than one ``<...>`` token is present
      we take the FIRST one (matches what Mail.app does internally).
    * Bare values without brackets are accepted as long as they're a
      single ``local@domain`` token with no whitespace.
    """
    if not raw:
        return ""
    s = raw.strip()
    # The regex handles three cases in one pass:
    #
    # * ``<id@x>``        - the canonical RFC 5322 shape.
    # * ``<<id@x>>``      - mailing-list double-wrap. ``<+`` and ``>+``
    #                       consume any number of nested brackets.
    # * ``<a@x> <b@x>``   - a header carrying multiple ids (typically a
    #                       References value mis-parsed as Message-ID).
    #                       The greedy ``<+`` anchors at the start so we
    #                       always take the FIRST id, matching Mail.app.
    #
    # The id body forbids whitespace and angle brackets so a malformed
    # ``<abc xyz@x>`` fails cleanly rather than returning ``abc``.
    m = re.match(r"<+\s*([^<>\s]+@[^<>\s]+)\s*>+", s)
    if m:
        candidate = m.group(1)
    # Bare id without brackets: only acceptable if it's a single
    # ``local@domain`` token with no whitespace and no leftover
    # brackets (which would indicate a garbled header).
    elif "@" in s and " " not in s and "<" not in s and ">" not in s:
        candidate = s
    else:
        return ""
    # Reject control bytes (\x00-\x1f, \x7f). Regex ``\s`` does NOT
    # match e.g. ``\x01``, and the bare fallback above only rejects a
    # literal space - but ``applescript._quote`` refuses control
    # characters, so a hostile Message-ID like ``<a\x01b@evil>`` would
    # otherwise crash script rendering MID-RUN (after ``pending`` rows
    # are journaled), strand those rows, and deterministically block
    # bulk/undo/sweep for the sender. Fail closed here instead.
    # Review 2026-07-07.
    if any(c < " " or c == "\x7f" for c in candidate):
        return ""
    return candidate


def messages_in_review(
    account: str, mailbox: str, *, mail_root: Path | None = None
) -> list[tuple[MessageRef, str]]:
    """What the index says is in a review mailbox now, with each Message-ID."""
    with connect() as conn:
        refs = messages_in_mailbox(conn, account, mailbox)
    return _resolve_message_ids(refs, mail_root=mail_root)[0]


def _prejournal_chunk_rows(
    *,
    verdict: str,
    label: str,
    chunk: list[Target],
    urls: dict[int, str],
    snapshot_db_path: Path | None,
    row_ids: dict[int, int],
) -> None:
    """Insert a ``pending`` snapshot row per message BEFORE the move.

    A move that succeeds but whose callback (or the whole process) dies then
    still leaves a row with the original location, so ``undo`` and ``sweep``
    can find the message. The new row ids land in ``row_ids`` by message
    number, for :func:`_mark_chunk_rows`.

    ``urls`` has each message's original mailbox URL by number.
    """
    dest_account = chunk[0].dest.account
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        # Close the TOCTOU window on the label/dest-account guard:
        # ``bulk_action``'s early check ran in a DIFFERENT connection,
        # and a second PROCESS (another MCP server instance - multiple
        # concurrent sessions are a real deployment here) can journal
        # rows for the same label between that check and this insert.
        # Grab the write lock FIRST (BEGIN IMMEDIATE), then re-validate
        # inside the same transaction that inserts: a conflict now
        # fails loudly BEFORE the AppleScript move instead of poisoning
        # the label with mixed dest_account (which would permanently
        # block undo/sweep). Review 2026-07-07.
        conn.commit()  # end any schema-init txn; no-op otherwise
        conn.execute("BEGIN IMMEDIATE")
        conflicting = snapshot.dest_accounts_for_label(conn, label) - {dest_account}
        if conflicting:
            raise RuntimeError(
                f"label {label!r} already carries snapshot rows for "
                f"dest_account(s) {sorted(conflicting)!r} != {dest_account!r} "
                "- concurrent writer detected; aborting before the move. "
                "Re-run with a distinct label."
            )
        snapshot.drop_pending(
            conn, label, [(t.message_id, urls[t.rowid]) for t in chunk]
        )
        for target in chunk:
            row_ids[target.rowid] = snapshot.record_move(
                conn,
                label,
                target.message_id,
                urls[target.rowid],
                original_account=target.source.account,
                # Where the message really goes: ``Folders/<label>`` on
                # Proton Bridge. Undo and sweep look there.
                dest_mailbox=target.dest.mailbox,
                dest_account=dest_account,
                status="pending",
                reason=f"{verdict}:pending",
            )


def _mark_chunk_rows(
    *,
    verdict: str,
    chunk: list[Target],
    result: applescript.BatchResult,
    snapshot_db_path: Path | None,
    row_ids: dict[int, int],
) -> None:
    """Flip this chunk's ``pending`` rows to ``moved`` or ``failed``.

    One transaction per chunk, in its own connection, so a slow script never
    holds a write lock.
    """
    moved = [row_ids[t.rowid] for t in chunk if t not in result.errors]
    failed = [row_ids[t.rowid] for t in result.errors]
    with snapshot.open_snapshot_db(snapshot_db_path) as conn:
        snapshot.mark_status(conn, moved, "moved", reason=verdict)
        snapshot.mark_status(
            conn, failed, "failed", reason=f"{verdict}:applescript_failed"
        )
