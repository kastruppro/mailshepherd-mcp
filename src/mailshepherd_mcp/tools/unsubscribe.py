"""``extract_unsubscribe_links`` - harvest unsubscribe affordances for a sender.

This bridges the read layer (Envelope Index) to the disk layer
(``.emlx`` parser). For a given sender we:

1. pick a few recent sample messages from the Envelope Index,
2. resolve each to its ``.emlx`` path on disk via the locator,
3. parse headers + body and pull out RFC 2369 / RFC 8058 unsubscribe
   data, plus body-anchor fallback,
4. consolidate the per-message results into one summary so the LLM
   gets the answer in a single tool call.

We never read more than ``max_messages`` ``.emlx`` files per call -
typically 3 - so token cost and disk I/O are both bounded.
"""

from __future__ import annotations

from pathlib import Path

from fastmcp import FastMCP
from typing_extensions import TypedDict

from ..classify.policy import (
    PolicyDecision,
    SenderAnalysisInput,
    UnsubscribeInfoInput,
    decide_policy,
)
from ..db import connect, probe_schema
from ..db.queries import (
    analyze_sender as _analyze_sender,
)
from ..db.queries import (
    sample_messages_for_sender,
)
from ..emlx import (
    EmlxNotFoundError,
    EmlxParseError,
    UnsubscribeInfo,
    extract_unsubscribe_info,
    locate_emlx,
    parse_emlx_headers,
)
from ..permissions import Permission
from ._meta import READ_ONLY, tags_for


class PolicyProposalResult(TypedDict, total=False):
    """Verdict + supporting evidence for one sender.

    Returned by ``propose_policy``. The ``verdict`` field is the
    bottom-line recommendation; ``signals`` and ``unsubscribe`` are
    included so the LLM can second-guess the rule engine when needed
    (e.g. the user has institutional knowledge about the sender that
    the regex doesn't see)."""

    sender: str
    verdict: (
        str  # protect | keep_subscribed_auto_dispose | unsubscribe_and_purge | active
    )
    confidence: float
    reasons: list[str]
    notes: list[str]
    signals: dict[str, object]
    unsubscribe: UnsubscribeLinkResult


class UnsubscribeLinkResult(TypedDict, total=False):
    """Consolidated unsubscribe summary for one sender.

    The ``one_click_url`` field is the only one the bulk action layer
    should attempt to drive automatically - everything else needs a
    human click. ``samples_checked`` and ``samples_succeeded`` let the
    LLM see whether the result is high- or low-confidence.
    """

    sender: str
    samples_checked: int
    samples_succeeded: int
    source: str  # "header" | "body" | "none"
    http_urls: list[str]
    mailto: str
    one_click: bool
    one_click_url: str
    list_id: str
    precedence: str
    errors: list[str]


def register(mcp: FastMCP, *, mail_root: Path | None = None) -> None:
    """Attach the ``extract_unsubscribe_links`` tool.

    Args:
        mcp: FastMCP instance.
        mail_root: Override the auto-detected Mail root (tests pass a
            tmp_path here; production code lets the locator auto-detect).
    """

    @mcp.tool(
        title="Extract unsubscribe links",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def extract_unsubscribe_links(
        sender: str,
        max_messages: int = 3,
        mailbox: str | None = None,
    ) -> UnsubscribeLinkResult:
        """Harvest unsubscribe URLs / mailto / one-click POST for a sender.

        Opens up to ``max_messages`` ``.emlx`` files on disk for the
        sender, parses ``List-Unsubscribe`` / ``List-Unsubscribe-Post``
        / ``List-ID`` / ``Precedence`` headers, and falls back to
        scanning the HTML body for ``<a href>`` anchors when no header
        is present. Returns the *consolidated* signals across all
        sampled messages so the LLM can decide policy in one call.

        ``one_click`` indicates RFC 8058 one-click support: a single
        ``POST`` to ``one_click_url`` with body
        ``List-Unsubscribe=One-Click`` unsubscribes the user with no
        further interaction. This is the only mode safe to drive
        automatically - every other URL needs a human click.

        Args:
            sender: Exact email address (case-insensitive). Use the
                value from ``triage_table.sender`` or
                ``protect_list.sender``.
            max_messages: How many recent messages to sample. Default
                3 - increasing it is rarely useful because
                List-Unsubscribe URLs from one sender are usually
                rotated per-recipient but identical per-mail.
            mailbox: Optional mailbox scope. Default ``None`` so we can
                still find an unsubscribe URL even if the user already
                archived everything.

        Returns:
            :class:`UnsubscribeLinkResult` - see field docs. Token cost
            is ~150 tokens per call regardless of the underlying
            message count.

        Example:
            >>> extract_unsubscribe_links("news@substack.example")
            {"sender": "news@substack.example",
             "samples_checked": 3, "samples_succeeded": 3,
             "source": "header",
             "http_urls": ["https://substack.example/unsub/abc"],
             "mailto": "mailto:unsub@substack.example",
             "one_click": true,
             "one_click_url": "https://substack.example/unsub/abc",
             "list_id": "abc.substack.example",
             "precedence": "bulk", "errors": []}
        """
        with connect() as conn:
            probe_schema(conn)
            samples = sample_messages_for_sender(
                conn,
                sender,
                n=max_messages,
                mailbox=mailbox,
            )

        if not samples:
            return _empty_result(sender)

        harvest = _harvest_unsubscribe(samples, mail_root=mail_root)
        harvest["sender"] = sender
        return harvest

    @mcp.tool(
        title="Propose sender policy",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def propose_policy(
        sender: str,
        max_messages: int = 3,
        mailbox: str | None = None,
        low_volume_threshold: int = 5,
        bulk_volume_threshold: int = 20,
    ) -> PolicyProposalResult | None:
        """Recommend one of the 4 buckets for a sender, with evidence.

        Composes ``analyze_sender`` + ``extract_unsubscribe_links`` and
        runs the pure rule engine in
        :func:`mailshepherd_mcp.classify.policy.decide_policy`. Use this
        as the *one* tool to call per sender once you've decided to act
        on them - it returns the bucket plus the signals it used so the
        LLM can show the user *why* and accept / override.

        Buckets:

        * ``protect`` - never touch. Flagged, recent reply, official
          mail, or low-volume + transactional.
        * ``keep_subscribed_auto_dispose`` - mixed stream (real
          receipts AND bulk marketing from the same address). Stay
          subscribed; auto-dispose old marketing in the background.
        * ``unsubscribe_and_purge`` - bulk sender with a working
          unsubscribe channel and no protect signals.
        * ``active`` - fallthrough; leave alone.

        The ``notes`` list may include caveats like
        ``manage_at_provider`` (mixed stream with no programmatic
        unsubscribe - user must cancel at the provider) and
        ``body_anchor_only`` (URL came from an HTML scan, less
        reliable).

        Args:
            sender: Exact email address (case-insensitive).
            max_messages: How many ``.emlx`` files to sample for
                unsubscribe-header extraction. Default 3.
            mailbox: Optional mailbox scope. Default ``None`` (every
                mailbox).
            low_volume_threshold: ≤ this count + transactional ⇒
                ``protect/low_volume_transactional``. Default 5.
            bulk_volume_threshold: ≥ this count is treated as bulk for
                routing into auto-dispose / unsubscribe. Default 20.

        Returns:
            :class:`PolicyProposalResult` or ``None`` if the sender is
            unknown to the Envelope Index. Token cost ~400 tokens.

        Example:
            >>> propose_policy("noreply@elgiganten.example")
            {"sender": "noreply@elgiganten.example",
             "verdict": "keep_subscribed_auto_dispose",
             "confidence": 0.75,
             "reasons": ["has_transactional", "bulk_volume_mixed_stream"],
             "notes": ["no_one_click_unsubscribe"],
             "signals": {"count_total": 240, "automated_ratio": 1.0,
                         "reply_count": 0, ...},
             "unsubscribe": {"source": "header",
                             "http_urls": [...], "one_click": false, ...}}
        """
        with connect() as conn:
            probe_schema(conn)
            analysis = _analyze_sender(conn, sender, mailbox=mailbox)
            if analysis is None or analysis.count_total == 0:
                return None
            samples = sample_messages_for_sender(
                conn, sender, n=max_messages, mailbox=mailbox
            )

        unsub = _harvest_unsubscribe(samples, mail_root=mail_root)

        ai = SenderAnalysisInput(
            count_total=analysis.count_total,
            flagged_count=analysis.count_flagged,
            reply_count=analysis.reply_count,
            last_reply_days=analysis.last_reply_days,
            has_apple_unsubscribe=analysis.has_apple_unsubscribe,
            automated_ratio=analysis.automated_ratio,
            has_transactional=(analysis.category_counts.get("transactional", 0) > 0),
            has_account=analysis.category_counts.get("account", 0) > 0,
            has_official=analysis.category_counts.get("official", 0) > 0,
            marketing_count=analysis.marketing_count,
            unclear_count=analysis.unclear_count,
        )
        ui = UnsubscribeInfoInput(
            source=unsub["source"],
            one_click=bool(unsub["one_click"]),
        )
        decision: PolicyDecision = decide_policy(
            ai,
            ui,
            low_volume_threshold=low_volume_threshold,
            bulk_volume_threshold=bulk_volume_threshold,
        )

        return {
            "sender": sender,
            "verdict": decision.verdict,
            "confidence": decision.confidence,
            "reasons": list(decision.reasons),
            "notes": list(decision.notes),
            "signals": {
                "count_total": analysis.count_total,
                "count_unread": analysis.count_unread,
                "count_flagged": analysis.count_flagged,
                "reply_count": analysis.reply_count,
                "last_reply_days": analysis.last_reply_days,
                "automated_ratio": analysis.automated_ratio,
                "marketing_count": analysis.marketing_count,
                "unclear_count": analysis.unclear_count,
                "category_counts": dict(analysis.category_counts),
                "has_apple_unsubscribe": analysis.has_apple_unsubscribe,
            },
            "unsubscribe": unsub,
        }


def _harvest_unsubscribe(
    samples: list,
    *,
    mail_root: Path | None,
) -> UnsubscribeLinkResult:
    """Open each sample .emlx and merge the per-message unsubscribe info.

    Shared by ``extract_unsubscribe_links`` and ``propose_policy``.
    Returns the same ``UnsubscribeLinkResult`` shape so callers can pass
    it straight to the LLM. Failures are collected into ``errors``
    instead of raised - one bad message must not block the rest of the
    harvest.
    """
    if not samples:
        return _empty_result("")

    consolidated_http: list[str] = []
    consolidated_mailto = ""
    one_click = False
    one_click_url = ""
    list_id = ""
    precedence = ""
    best_source = "none"
    errors: list[str] = []
    successes = 0

    for sm in samples:
        try:
            path = locate_emlx(
                sm.rowid,
                mailbox_url=sm.mailbox_url or None,
                mail_root=mail_root,
            )
        except EmlxNotFoundError as e:
            errors.append(f"rowid={sm.rowid}: {e}")
            continue
        try:
            parsed = parse_emlx_headers(path)
        except (EmlxParseError, OSError) as e:
            # OSError too: the .emlx can vanish or become
            # unreadable between locate_emlx and the parse (Mail.app
            # moved/deleted it, or an FDA hiccup). One bad file must
            # degrade to a per-sample error, never abort the harvest.
            errors.append(f"rowid={sm.rowid}: {e}")
            continue

        info: UnsubscribeInfo = extract_unsubscribe_info(parsed)
        successes += 1

        if best_source == "none" and info.source != "none":
            best_source = info.source
        elif info.source == "header":
            best_source = "header"

        for url in info.http_urls:
            if url not in consolidated_http:
                consolidated_http.append(url)
        if not consolidated_mailto and info.mailto:
            consolidated_mailto = info.mailto
        if info.one_click and not one_click:
            # ``info.one_click`` guarantees an https header-URL exists;
            # pick the first https one - RFC 8058 forbids plain http as
            # the auto-POST target. Review 2026-07-07.
            https_url = next(
                (u for u in info.http_urls if u.lower().startswith("https://")),
                "",
            )
            if https_url:
                one_click = True
                one_click_url = https_url
        if not list_id and info.list_id:
            list_id = info.list_id
        if not precedence and info.precedence:
            precedence = info.precedence

    return {
        "sender": "",  # filled by caller; not needed for propose_policy
        "samples_checked": len(samples),
        "samples_succeeded": successes,
        "source": best_source,
        "http_urls": consolidated_http,
        "mailto": consolidated_mailto,
        "one_click": one_click,
        "one_click_url": one_click_url,
        "list_id": list_id,
        "precedence": precedence,
        "errors": errors,
    }


def _empty_result(sender: str) -> UnsubscribeLinkResult:
    return {
        "sender": sender,
        "samples_checked": 0,
        "samples_succeeded": 0,
        "source": "none",
        "http_urls": [],
        "mailto": "",
        "one_click": False,
        "one_click_url": "",
        "list_id": "",
        "precedence": "",
        "errors": [],
    }
