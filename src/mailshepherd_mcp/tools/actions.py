"""MCP tools that change mail: ``bulk_action`` / ``undo`` / ``sweep_temp_folder``.

Thin wrappers. The logic and the safety rules live in :mod:`actions.bulk`
and :mod:`actions.labels`. This file checks the permission, takes the Mail
lock, runs the blocking work in a thread and holds the texts the LLM reads.

Token cost (all three combined): well under 500 tokens per call.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastmcp import FastMCP
from typing_extensions import TypedDict

from .. import permissions
from ..actions import bulk, labels, snapshot
from ..actions._lock import MUTATION_LOCK
from ..permissions import Permission
from ._meta import DISPOSES_MAIL, MOVES_MAIL, READ_ONLY, RESTORES_MAIL, tags_for

DEFAULT_MAX_MESSAGES = 200
"""Cap when the LLM doesn't pass ``max_messages``."""


class BulkActionResultDict(TypedDict, total=False):
    """JSON shape returned by ``bulk_action``."""

    verdict: str
    sender: str
    label: str
    dest_mailbox: str
    candidates: int
    resolvable: int
    moved: int
    failed: int
    skipped: int
    applied: bool
    unclear: int
    reason: str
    failed_message_ids: list[str]
    errors: list[str]
    partial: bool
    remaining: int
    source_account: str
    accounts: list[dict[str, object]]


class SnapshotsListResultDict(TypedDict, total=False):
    """JSON shape returned by ``list_snapshots``."""

    labels: list[dict[str, str | int]]


def register(
    mcp: FastMCP,
    *,
    snapshot_db_path: Path | None = None,
    mail_root: Path | None = None,
) -> None:
    """Register the three action tools on ``mcp``.

    Args:
        mcp: FastMCP instance.
        snapshot_db_path: Override the snapshot DB location. ``None``
            uses :data:`actions.snapshot.DEFAULT_SNAPSHOT_DB`.
        mail_root: Override the auto-detected mail root. Tests pass a
            tmp directory; production passes ``None``.

    The temp ``MCP-Trashed-YYYY-MM-DD`` mailbox is created in the
    SAME account as the source messages (auto-detected from
    candidates, or explicit via ``bulk_action(source_account=...)``).
    Cross-store moves are intentionally not supported - they fail
    silently in AppleScript and were the root cause of the
    pre-2026-05-18 production bug.
    """

    @mcp.tool(
        title="Bulk move to review mailbox",
        tags=tags_for(Permission.MOVE),
        annotations=MOVES_MAIL,
    )
    async def bulk_action(
        verdict: str,
        sender: str,
        apply: bool = False,
        max_messages: int | None = None,
        auto_dispose_days: int = bulk.DEFAULT_AUTO_DISPOSE_DAYS,
        mailbox: str | None = None,
        source_account: str | None = None,
        label: str | None = None,
    ) -> BulkActionResultDict:
        """Run a policy verdict for a sender. Safe-by-default (dry-run).

        WORKFLOW: This tool is two-phase by design.

        1. Call with ``apply=False`` first to preview. Returns
           candidate count, the planned ``label``, and (when
           successful) the auto-detected ``source_account``.
        2. Show the user the result: "I'll move N messages from
           <sender> into <label> in account <source_account>.
           Confirm?"
        3. Only after the user confirms, call again with
           ``apply=True``.

        If the result reports ``reason="multiple_source_accounts"``,
        DO NOT re-call with ``apply=True``. Show the user the list
        of ``accounts`` (with per-account candidate counts) and ask
        which to operate on. Re-call with explicit
        ``source_account=<uuid>``.

        If the result reports ``reason="sender_is_protected"``, the
        server refused because the sender mixes transactional and
        marketing mail. Suggest the user route to
        ``keep_subscribed_auto_dispose`` instead (which auto-skips
        receipts) or pick a more specific filter.

        If the result reports ``reason="receipts_not_separable"``, nothing
        was moved: ``unclear`` of the messages have no receipt word in the
        subject, but no unsubscribe link either, so they can be receipts in
        words the server doesn't know. After ``unsubscribe_and_purge``,
        preview ``keep_subscribed_auto_dispose``, which moves only the clear
        newsletters. If that says the same, leave the sender's mail where it
        is and tell the user why. Do not try another way.

        If the result reports ``reason="gmail_not_supported"``, nothing
        was moved and no retry will help: in a Gmail account Mail only
        adds a label, and the mail stays in the inbox. Tell the user, and
        suggest that they search for ``from:<sender>`` in Gmail and move
        or delete the mail there.
        Do not use AppleScript or a shell instead.

        If the result reports ``reason="no_resolvable_message_ids"``,
        Mail has no usable id for these messages and no retry will help.
        Stop, and tell the user they can sort the mailbox by sender in
        Mail and move them by hand. Do not use AppleScript or a shell
        instead: that skips the receipt guard and can't be undone.

        Verdicts:

        * ``protect`` / ``active`` - no-op. Returned for completeness so
          the LLM can call this tool unconditionally after
          ``propose_policy`` without branching.
        * ``unsubscribe_and_purge`` - move every non-flagged message
          from the sender into today's ``MCP-Trashed-YYYY-MM-DD``
          mailbox. Refused unless all of it is clear newsletters.
          Snapshot DB records the original location so ``undo`` can
          restore.
        * ``keep_subscribed_auto_dispose`` - move only clear newsletters
          (unsubscribe link, no receipt word in the subject) older than
          ``auto_dispose_days``. Everything else stays put.

        **Apply is False by default.** First call always returns the
        candidate count without touching Mail.app. To actually move,
        re-call with ``apply=True``. Applying needs the ``move``
        permission (role ``organizer`` or ``admin``); without it the call
        raises a permission error that tells the user how to grant it.

        Args:
            verdict: Output of ``propose_policy``.
            sender: Email address (case-insensitive).
            apply: ``False`` = dry-run preview (default); ``True`` =
                actually move messages.
            max_messages: Cap on candidates. ``None`` (default) caps at
                DEFAULT_MAX_MESSAGES (200) to fit inside the MCP
                client's tool-call timeout. Pass an explicit number to
                override.
            auto_dispose_days: Grace period for auto-dispose.
                Default 30.
            mailbox: Mailbox scope. ``None`` spans everything except
                Trash, and Proton's ``All Mail`` and ``Labels/``, which
                only show mail that also lies in a real folder.
            source_account: If None (default), auto-detect from
                candidates. If they span multiple accounts, the call
                refuses with ``reason="multiple_source_accounts"`` and
                a per-account count list - ask the user which to
                operate on, then re-call with explicit UUID. Explicit
                UUID scopes both the candidate query AND the
                destination temp mailbox to that account, ensuring
                same-store moves only.
            label: Override the destination mailbox name. Defaults to
                today's ``MCP-Trashed-YYYY-MM-DD``. Pass an explicit
                label (e.g. ``"MCP-Trashed-2026-05-18-A"``) when
                running two ``bulk_action`` calls on the same day
                against different ``source_account``s - otherwise
                both runs produce the same ``MCP-Trashed-YYYY-MM-DD``
                label, their snapshot rows mix in the DB, and
                ``undo``/``sweep`` will refuse with
                ``RuntimeError: snapshot label … has mixed
                dest_account``.

        Returns:
            Counts and the snapshot label. ``applied`` is the trustable
            field: if False, no subprocess fired. If ``failed`` is above
            0, those messages were not moved, and ``errors`` has up to
            three of the reasons Mail gave: tell the user. ``unclear`` is
            how many were left because they might be receipts: tell the
            user that too. If ``partial``
            is true, call again to do the ``remaining`` ones.

        Example:
            >>> bulk_action("unsubscribe_and_purge",
            ...             "noreply@news.example", apply=False)
            {"verdict": "unsubscribe_and_purge",
             "sender": "noreply@news.example",
             "label": "MCP-Trashed-2026-05-17",
             "candidates": 47, "resolvable": 47,
             "moved": 0, "failed": 0, "skipped": 0,
             "applied": false, "unclear": 0, "reason": "dry_run"}
        """

        if apply:
            permissions.require(Permission.MOVE)

        # SQLite reads ``LIMIT -1`` as "no limit", so zero and negative
        # values fall back to the default cap.
        cap = max_messages if max_messages and max_messages > 0 else None

        def _run() -> bulk.BulkActionResult:
            return bulk.bulk_action(
                verdict,
                sender,
                apply=apply,
                max_messages=cap or DEFAULT_MAX_MESSAGES,
                auto_dispose_days=auto_dispose_days,
                mailbox=mailbox,
                label=label,
                source_account=source_account,
                snapshot_db_path=snapshot_db_path,
                mail_root=mail_root,
            )

        def _impl() -> BulkActionResultDict:
            # A preview never talks to Mail, so it doesn't wait for one
            # that does.
            if apply:
                with MUTATION_LOCK:
                    result = _run()
            else:
                result = _run()
            out: BulkActionResultDict = {
                "verdict": result.verdict,
                "sender": result.sender,
                "label": result.label,
                "dest_mailbox": result.dest_mailbox,
                "candidates": result.candidates,
                "resolvable": result.resolvable,
                "moved": result.moved,
                "failed": result.failed,
                "skipped": result.skipped,
                "applied": result.applied,
                "unclear": result.unclear,
                "reason": result.reason,
            }
            if result.failed_message_ids:
                out["failed_message_ids"] = result.failed_message_ids
            if result.errors:
                out["errors"] = result.errors
            if result.partial:
                out["partial"] = True
                out["remaining"] = result.remaining
            if result.source_account is not None:
                out["source_account"] = result.source_account
            if result.accounts is not None:
                out["accounts"] = result.accounts
            return out

        return await asyncio.to_thread(_impl)

    @mcp.tool(
        title="Undo bulk move",
        tags=tags_for(Permission.RESTORE),
        annotations=RESTORES_MAIL,
    )
    async def undo(label: str) -> labels.UndoResult:
        """Restore every message recorded under ``label`` to its original mailbox.

        WORKFLOW: ``undo`` reverses one entire ``bulk_action`` label.

        1. Call with the ``label`` returned by an earlier
           ``bulk_action``. Returns ``restored`` count.
        2. Optionally call ``list_snapshots`` first to confirm which
           labels are still in ``moved`` state (i.e. eligible for
           undo).

        The destination account is automatically resolved from the
        snapshot rows - no ``source_account`` parameter needed.

        Moves every message under ``label`` that is still in the review
        mailbox back to its original mailbox. Messages that were already
        undone or swept are left alone.

        If ``failed`` is above 0, those messages stay eligible, and
        ``errors`` has up to three of the reasons: call ``undo`` once
        more. If they fail again, tell the user the reasons. If ``partial``
        is true, call again with the same label to do the ``remaining``
        ones. A slow account may need many calls.

        Args:
            label: The ``MCP-Trashed-YYYY-MM-DD`` string returned by
                an earlier ``bulk_action`` call.

        Returns:
            Counts. ``eligible`` = journal rows found for the label;
            ``restored`` = messages Mail moved back; ``failed`` =
            messages that are not in the review mailbox or that Mail
            couldn't move; ``errors`` = why.

        Example:
            >>> undo("MCP-Trashed-2026-05-17")
            {"label": "MCP-Trashed-2026-05-17", "eligible": 47,
             "restored": 47, "failed": 0, "reason": "undone"}
        """

        permissions.require(Permission.RESTORE)

        def _impl() -> labels.UndoResult:
            with MUTATION_LOCK:
                return labels.undo(
                    label, snapshot_db_path=snapshot_db_path, mail_root=mail_root
                )

        return await asyncio.to_thread(_impl)

    @mcp.tool(
        title="Sweep review mailbox to Trash",
        tags=tags_for(Permission.DISPOSE),
        annotations=DISPOSES_MAIL,
    )
    async def sweep_temp_folder(
        label: str,
        cooling_days: int = 7,
    ) -> labels.SweepResult:
        """Dispose of a temp mailbox to Trash after a cooling period.

        WORKFLOW: ``sweep_temp_folder`` is the final disposal stage -
        it moves one entire label's messages to the account's **Trash**
        after the cooling period has elapsed. NOTE: Mail.app's AppleScript
        ``delete`` verb moves messages to Trash; it does not erase them.
        They remain recoverable from Trash until Mail empties it (per the
        account's own "erase deleted messages" policy) or the user empties
        it manually. This is the intended, conservative behaviour.

        1. Call ``list_snapshots`` first. A label is eligible when its
           ``latest_moved_at`` is at least ``cooling_days`` ago.
        2. Confirm with the user explicitly. ``undo`` no longer works
           after a sweep (the snapshot rows are marked ``swept``), though
           the messages themselves can still be recovered from Trash
           until Mail purges it.
        3. The destination account is automatically resolved from the
           snapshot rows - no ``source_account`` parameter needed.

        Refuses to fire unless:

        1. ``label`` matches the ``MCP-Trashed-YYYY-MM-DD`` shape - the
           tool will NEVER dispose from a real mailbox.
        2. The NEWEST move under the label is at least ``cooling_days``
           old. The whole label goes at once, so one recent move blocks
           it.

        If ``failed`` is above 0, those messages stay eligible, and
        ``errors`` has up to three of the reasons: call once more. If
        ``partial`` is true, call again with the same label to do the
        ``remaining`` ones.

        Args:
            label: The temp mailbox to sweep. Must be the same name
                ``bulk_action`` produced.
            cooling_days: Minimum age (days) of the newest move in the
                label. Default 7, which is also the minimum: a lower
                value is raised to 7. Gives the user a week to spot
                anything we shouldn't have removed.

        Returns:
            Counts, plus ``newest_move_age_days`` and the enforced
            ``cooling_days``. When the cooling check fails, ``reason`` is
            ``cooling_period_not_elapsed`` and nothing is touched.

        Example:
            >>> sweep_temp_folder("MCP-Trashed-2026-05-17")
            {"label": "MCP-Trashed-2026-05-17", "eligible": 47,
             "deleted": 47, "failed": 0, "cooling_days": 7,
             "newest_move_age_days": 9.4, "reason": "swept"}
        """

        permissions.require(Permission.DISPOSE)

        def _impl() -> labels.SweepResult:
            with MUTATION_LOCK:
                return labels.sweep(
                    label,
                    cooling_days,
                    snapshot_db_path=snapshot_db_path,
                    mail_root=mail_root,
                )

        return await asyncio.to_thread(_impl)

    @mcp.tool(
        title="List bulk-move labels",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def list_snapshots(limit: int = 20) -> SnapshotsListResultDict:
        """List recent ``bulk_action`` labels with their counts and status.

        Use to find labels eligible for ``undo`` or
        ``sweep_temp_folder``, or to confirm an earlier run actually
        moved what you expected.

        Args:
            limit: Max labels returned. Default 20.

        Returns:
            One entry per label, newest first. In ``status_summary``,
            only ``moved`` is confirmed to be in the review mailbox.
            ``unconfirmed`` was written down before a move that then
            failed or timed out, so the mail is probably still where it
            was. ``undone`` and ``swept`` are finished, and ``failed`` was
            never moved.

        Example:
            >>> list_snapshots(limit=1)
            {"labels": [{"label": "MCP-Trashed-2026-05-17", "count": 47,
                         "latest_moved_at": "2026-05-17T09:12:00+00:00",
                         "status_summary": "moved=47"}]}
        """
        with snapshot.open_snapshot_db(snapshot_db_path) as conn:
            rows = snapshot.list_snapshots(conn, limit=limit)
        return {
            "labels": [
                {
                    "label": label,
                    "count": count,
                    "latest_moved_at": last_at,
                    "status_summary": summary,
                }
                for (label, count, last_at, summary) in rows
            ]
        }
