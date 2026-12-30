"""Decide a 4-bucket policy for a single sender.

The function :func:`decide_policy` is **pure** - it takes pre-computed
inputs (a :class:`SenderAnalysis` from the read layer plus an
:class:`UnsubscribeInfo`-shaped dict from the .emlx harvester) and
returns a verdict. No DB, no filesystem. That makes it the easiest
piece of business logic to unit-test, and lets the MCP tool wrapper
stay a thin orchestration shell.

Buckets
-------

* ``protect`` - never touch. Flagged, recent replies, public-sector
  mail, or low-volume mail with transactional subjects (the classic
  buried-invoice case).
* ``keep_subscribed_auto_dispose`` - mixed stream where one address
  sends both receipts and marketing (Elgiganten, Bilka, Apple). We
  stay subscribed but auto-dispose old marketing in the background.
* ``unsubscribe_and_purge`` - pure newsletter / bulk with a working
  unsubscribe channel and no protect signals.
* ``active`` - everything else. Human-looking, low volume, no clear
  policy. Leave it alone.

The note ``manage_at_provider`` is attached when a sender carries
genuine transactional content but offers no programmatic unsubscribe
(Apple's ``no_reply@email.apple.com`` is the canonical case). The LLM
uses this to suggest the user cancel the subscription at the provider
side rather than via email.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

PolicyVerdict = Literal[
    "protect",
    "keep_subscribed_auto_dispose",
    "unsubscribe_and_purge",
    "active",
]


# Where the same constant lives next to the related code in queries.py.
# We re-import rather than redefine so the 90-day threshold stays in
# exactly one place.
from ..db.queries import REPLIED_RECENT_DAYS  # noqa: E402


@dataclass(frozen=True)
class SenderAnalysisInput:
    """The subset of ``SenderAnalysis`` :func:`decide_policy` reads.

    Spelled out as its own dataclass so policy decisions can be tested
    with hand-built inputs (no Envelope Index fixture required).
    """

    count_total: int
    flagged_count: int
    reply_count: int
    last_reply_days: int | None
    has_apple_unsubscribe: bool
    automated_ratio: float
    has_transactional: bool
    has_account: bool
    has_official: bool
    marketing_count: int
    """Mail that is clearly a newsletter; see ``SenderAnalysis``."""
    unclear_count: int
    """Mail that can't be told from a receipt."""


@dataclass(frozen=True)
class UnsubscribeInfoInput:
    """The subset of unsubscribe data :func:`decide_policy` reads.

    A subset of :class:`mailshepherd_mcp.emlx.unsubscribe.UnsubscribeInfo`.
    """

    source: str  # "header" | "body" | "none"
    one_click: bool


@dataclass(frozen=True)
class PolicyDecision:
    """Result of :func:`decide_policy`.

    Carries the bucket plus the reasoning so the LLM can show the user
    why this sender got this verdict and decide whether to override.
    """

    verdict: PolicyVerdict
    confidence: float
    """Range [0, 1]. ≥0.8 = trust the verdict, 0.5-0.8 = double-check,
    <0.5 = the inputs were ambiguous and the LLM should look closer."""
    reasons: list[str] = field(default_factory=list)
    """Each reason is one short tag (``flagged``, ``replied_recent``,
    ``has_one_click``, …) so the LLM can group and explain them."""
    notes: list[str] = field(default_factory=list)
    """Free-form caveats: ``manage_at_provider``,
    ``body_anchor_only``, ``no_unsubscribe_channel``. Useful when the
    verdict is right but the *execution* needs human judgement."""


def decide_policy(
    analysis: SenderAnalysisInput,
    unsubscribe: UnsubscribeInfoInput,
    *,
    low_volume_threshold: int = 5,
    bulk_volume_threshold: int = 20,
) -> PolicyDecision:
    """Map the inputs to a 4-bucket policy + reasons + notes.

    Decision order (first hit wins):

    1. **protect** - any strong "keep" signal: flagged mail, recent
       reply, official Danish-public-sector subject, or the classic
       low-volume transactional case (an invoice from a sender you've
       seen once).
    2. **keep_subscribed_auto_dispose** - the address carries genuine
       transactional or account mail AND has bulk volume. We can't
       unsubscribe (we'd lose receipts) but we can quietly auto-dispose
       old marketing.
    3. **unsubscribe_and_purge** - bulk-shaped sender with a working
       unsubscribe channel and zero protect signals. A sender with any
       transactional/account subject never lands here. One with mail that
       can't be told from a receipt gets ``keep_subscribed_auto_dispose``
       (which moves only the clear newsletters) or ``active``, with the
       reason ``receipts_not_separable``.
    4. **active** - fallthrough. Probably a person you correspond with
       occasionally, or a sub-bulk sender with transactional/account
       mail; leave alone.

    Args:
        analysis: Read-layer aggregate signals.
        unsubscribe: Disk-layer harvested unsubscribe data.
        low_volume_threshold: At-or-below this count + transactional
            subject ⇒ low-volume protect. Default 5.
        bulk_volume_threshold: At-or-above this count is treated as
            "bulk" for the purposes of routing into the auto-dispose
            and unsubscribe buckets. Default 20.

    Returns:
        :class:`PolicyDecision`.
    """
    reasons: list[str] = []
    notes: list[str] = []

    # --- protect rules ----------------------------------------------------
    protect_reasons: list[str] = []
    if analysis.flagged_count > 0:
        protect_reasons.append("flagged")
    if (
        analysis.reply_count > 0
        and analysis.last_reply_days is not None
        and analysis.last_reply_days <= REPLIED_RECENT_DAYS
    ):
        protect_reasons.append("replied_recent")
    if analysis.has_official:
        protect_reasons.append("has_official")
    if analysis.has_transactional and analysis.count_total <= low_volume_threshold:
        protect_reasons.append("low_volume_transactional")

    if protect_reasons:
        reasons.extend(protect_reasons)
        # Confidence is highest for explicit human signals (flagged,
        # recent reply). The low-volume transactional case carries
        # slightly less confidence because the subject regex can
        # occasionally match a marketing line like
        # "Order yours today!".
        if "flagged" in protect_reasons or "replied_recent" in protect_reasons:
            confidence = 0.9
        elif "has_official" in protect_reasons:
            confidence = 0.85
        else:
            confidence = 0.75
        return PolicyDecision(
            verdict="protect",
            confidence=confidence,
            reasons=reasons,
            notes=notes,
        )

    # --- keep_subscribed_auto_dispose rules ------------------------------
    has_unsub_channel = unsubscribe.source != "none" or analysis.has_apple_unsubscribe
    has_one_click = unsubscribe.one_click
    bulk_volume = analysis.count_total >= bulk_volume_threshold

    # The address carries real transactional/account content AND has
    # bulk volume → mixed stream. Unsubscribing would lose the
    # receipts; we keep the subscription and dispose old marketing.
    if (analysis.has_transactional or analysis.has_account) and bulk_volume:
        if analysis.has_transactional:
            reasons.append("has_transactional")
        if analysis.has_account:
            reasons.append("has_account")
        reasons.append("bulk_volume_mixed_stream")
        # Note for the LLM: no programmatic unsubscribe means the user
        # must cancel the actual subscription/relationship at the
        # provider side (Apple ID, bank app, …) - there's no header to
        # POST against.
        if not has_one_click and not has_unsub_channel:
            notes.append("manage_at_provider")
        elif not has_one_click:
            notes.append("no_one_click_unsubscribe")
        if analysis.unclear_count and not analysis.marketing_count:
            # Right verdict, but bulk_action will find nothing it may move.
            notes.append("receipts_not_separable")
        return PolicyDecision(
            verdict="keep_subscribed_auto_dispose",
            confidence=0.75,
            reasons=reasons,
            notes=notes,
        )

    # --- unsubscribe_and_purge rules -------------------------------------
    bulky_or_automated = bulk_volume or analysis.automated_ratio >= 0.7
    # A sender with transactional/account mail below bulk volume reaches
    # here (the protect rule only covers <= low_volume transactional, the
    # mixed-stream rule needs bulk volume). Purging it would recommend
    # disposing receipts/signups, so it falls through to ``active``.
    # Review 2026-10-14.
    has_keep_signal = analysis.has_transactional or analysis.has_account
    purgeable = has_unsub_channel and bulky_or_automated and not has_keep_signal
    if purgeable and analysis.unclear_count:
        reasons.append("receipts_not_separable")
        if analysis.marketing_count and bulk_volume:
            reasons.append("bulk_volume")
            return PolicyDecision(
                verdict="keep_subscribed_auto_dispose",
                confidence=0.6,
                reasons=reasons,
                notes=notes,
            )
    elif purgeable:
        if has_one_click:
            reasons.append("has_one_click_unsubscribe")
            confidence = 0.85
        elif unsubscribe.source == "header":
            reasons.append("has_unsubscribe_header")
            confidence = 0.7
        elif unsubscribe.source == "body":
            reasons.append("body_anchor_unsubscribe")
            notes.append("body_anchor_only")
            confidence = 0.55
        else:
            # Only Apple's pre-computed signal said yes.
            reasons.append("apple_unsubscribe_flag")
            confidence = 0.6
        if bulk_volume:
            reasons.append("bulk_volume")
        if analysis.automated_ratio >= 0.7:
            reasons.append("highly_automated")
        if (
            analysis.reply_count > 0
            and analysis.last_reply_days is not None
            and analysis.last_reply_days > REPLIED_RECENT_DAYS
        ):
            reasons.append("replied_historical")
            notes.append("user_replied_long_ago")
            confidence = min(confidence, 0.65)
        return PolicyDecision(
            verdict="unsubscribe_and_purge",
            confidence=confidence,
            reasons=reasons,
            notes=notes,
        )

    # --- active fallthrough ----------------------------------------------
    # No strong cleanup signal AND no strong protect signal. Most often
    # a low-volume human correspondent we just haven't replied to
    # recently.
    if analysis.reply_count > 0:
        reasons.append("replied_historical")
    if analysis.count_total <= low_volume_threshold:
        reasons.append("low_volume")
    if analysis.automated_ratio < 0.3:
        reasons.append("low_automation")
    if analysis.has_transactional:
        reasons.append("has_transactional")
    if analysis.has_account:
        reasons.append("has_account")
    if not reasons:
        reasons.append("no_strong_signal")
    if not has_unsub_channel and bulky_or_automated:
        notes.append("no_unsubscribe_channel")
    return PolicyDecision(
        verdict="active",
        confidence=0.4,
        reasons=reasons,
        notes=notes,
    )
