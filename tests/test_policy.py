"""Unit tests for the pure policy-decision engine.

These tests exercise :func:`mailshepherd_mcp.classify.policy.decide_policy`
with hand-built inputs so we never need the Envelope Index or the .emlx
layer. The integration glue is covered separately in
``test_unsubscribe_tool.py``.
"""

from __future__ import annotations

from mailshepherd_mcp.classify.policy import (
    SenderAnalysisInput,
    UnsubscribeInfoInput,
    decide_policy,
)


def _ai(**overrides) -> SenderAnalysisInput:
    """Build a SenderAnalysisInput with sensible defaults for tests."""
    base = dict(
        count_total=10,
        flagged_count=0,
        reply_count=0,
        last_reply_days=None,
        has_apple_unsubscribe=False,
        automated_ratio=0.0,
        has_transactional=False,
        has_account=False,
        has_official=False,
        marketing_count=10,
        unclear_count=0,
    )
    base.update(overrides)
    return SenderAnalysisInput(**base)


def _ui(**overrides) -> UnsubscribeInfoInput:
    base = dict(
        source="none",
        one_click=False,
    )
    base.update(overrides)
    return UnsubscribeInfoInput(**base)


# ---------------------------------------------------------------------------
# protect
# ---------------------------------------------------------------------------


def test_flagged_message_protects() -> None:
    d = decide_policy(_ai(flagged_count=1, count_total=100), _ui())
    assert d.verdict == "protect"
    assert "flagged" in d.reasons
    assert d.confidence >= 0.9


def test_recent_reply_protects() -> None:
    d = decide_policy(
        _ai(reply_count=2, last_reply_days=14, count_total=500),
        _ui(source="header"),
    )
    assert d.verdict == "protect"
    assert "replied_recent" in d.reasons


def test_official_subject_protects_even_at_volume() -> None:
    d = decide_policy(
        _ai(has_official=True, count_total=80),
        _ui(),
    )
    assert d.verdict == "protect"
    assert "has_official" in d.reasons


def test_low_volume_transactional_protects() -> None:
    """The classic find_buried_important case - one invoice from
    a sender we've seen once."""
    d = decide_policy(
        _ai(has_transactional=True, count_total=1),
        _ui(),
    )
    assert d.verdict == "protect"
    assert "low_volume_transactional" in d.reasons


# ---------------------------------------------------------------------------
# keep_subscribed_auto_dispose
# ---------------------------------------------------------------------------


def test_mixed_stream_keeps_subscribed() -> None:
    """Elgiganten case: bulk marketing + occasional receipts."""
    d = decide_policy(
        _ai(
            count_total=200,
            has_transactional=True,
            automated_ratio=0.95,
        ),
        _ui(source="header", one_click=True),
    )
    assert d.verdict == "keep_subscribed_auto_dispose"
    assert "has_transactional" in d.reasons
    assert "bulk_volume_mixed_stream" in d.reasons


def test_mixed_stream_without_unsub_notes_manage_at_provider() -> None:
    """Apple case: receipts + marketing, no programmatic unsubscribe."""
    d = decide_policy(
        _ai(
            count_total=1930,
            has_transactional=True,
            has_account=True,
            has_apple_unsubscribe=False,
            automated_ratio=1.0,
        ),
        _ui(source="none"),
    )
    assert d.verdict == "keep_subscribed_auto_dispose"
    assert "manage_at_provider" in d.notes


def test_mixed_stream_partial_unsub_notes_no_one_click() -> None:
    """Header present but no RFC 8058 one-click → user can still cancel
    via the URL but it needs interaction."""
    d = decide_policy(
        _ai(
            count_total=200,
            has_transactional=True,
            automated_ratio=0.9,
        ),
        _ui(source="header", one_click=False),
    )
    assert d.verdict == "keep_subscribed_auto_dispose"
    assert "no_one_click_unsubscribe" in d.notes


# ---------------------------------------------------------------------------
# unsubscribe_and_purge
# ---------------------------------------------------------------------------


def test_pure_newsletter_with_one_click_is_unsub_and_purge() -> None:
    d = decide_policy(
        _ai(count_total=50, automated_ratio=1.0),
        _ui(source="header", one_click=True),
    )
    assert d.verdict == "unsubscribe_and_purge"
    assert "has_one_click_unsubscribe" in d.reasons
    assert d.confidence >= 0.8


def test_body_only_unsubscribe_lowers_confidence_and_adds_note() -> None:
    d = decide_policy(
        _ai(count_total=50, automated_ratio=1.0),
        _ui(source="body", one_click=False),
    )
    assert d.verdict == "unsubscribe_and_purge"
    assert "body_anchor_unsubscribe" in d.reasons
    assert "body_anchor_only" in d.notes
    assert d.confidence < 0.7


def test_historic_reply_to_bulk_sender_still_unsub_but_caveated() -> None:
    """oldfriend-but-now-spam case: we DID reply once, 200 days ago,
    but the sender is overwhelmingly bulk marketing now."""
    d = decide_policy(
        _ai(
            count_total=80,
            automated_ratio=1.0,
            reply_count=1,
            last_reply_days=200,
        ),
        _ui(source="header", one_click=True),
    )
    assert d.verdict == "unsubscribe_and_purge"
    assert "replied_historical" in d.reasons
    assert "user_replied_long_ago" in d.notes
    assert d.confidence <= 0.65


def test_apple_flag_alone_routes_to_unsub() -> None:
    """No header, no body, but Apple Mail flagged it as having an
    unsubscribe via its own ML pipeline."""
    d = decide_policy(
        _ai(
            count_total=80,
            has_apple_unsubscribe=True,
            automated_ratio=0.9,
        ),
        _ui(source="none"),
    )
    assert d.verdict == "unsubscribe_and_purge"
    assert "apple_unsubscribe_flag" in d.reasons


# ---------------------------------------------------------------------------
# active fallthrough
# ---------------------------------------------------------------------------


def test_low_volume_human_correspondent_is_active() -> None:
    d = decide_policy(
        _ai(count_total=3, automated_ratio=0.0),
        _ui(),
    )
    assert d.verdict == "active"


def test_historic_reply_no_bulk_signals_is_active() -> None:
    """oldfriend case from the fixture: we replied long ago, no bulk
    behaviour - leave alone."""
    d = decide_policy(
        _ai(
            count_total=1,
            reply_count=1,
            last_reply_days=200,
        ),
        _ui(),
    )
    assert d.verdict == "active"
    assert "replied_historical" in d.reasons


def test_no_unsub_channel_on_bulk_sender_is_active_with_note() -> None:
    """Sender looks like spam (bulk + automated) but offers no way to
    unsubscribe - we can't safely purge, so it falls to active with a
    diagnostic note."""
    d = decide_policy(
        _ai(count_total=80, automated_ratio=1.0),
        _ui(source="none"),
    )
    assert d.verdict == "active"
    assert "no_unsubscribe_channel" in d.notes


def test_sub_bulk_account_sender_is_not_purged() -> None:
    """Review 2026-10-14: an automated account sender below
    bulk volume (signups, verifications) fell through protect and the
    mixed-stream rule straight into ``unsubscribe_and_purge``."""
    d = decide_policy(
        _ai(count_total=3, automated_ratio=1.0, has_account=True),
        _ui(source="header", one_click=True),
    )
    assert d.verdict == "active"
    assert "has_account" in d.reasons


def test_mid_volume_transactional_sender_is_not_purged() -> None:
    """Transactional sender with 6-19 messages: above the low-volume
    protect cut-off, below bulk volume. Must not be purged."""
    d = decide_policy(
        _ai(
            count_total=12,
            automated_ratio=1.0,
            has_transactional=True,
        ),
        _ui(source="header", one_click=True),
    )
    assert d.verdict == "active"
    assert "has_transactional" in d.reasons


# ---------------------------------------------------------------------------
# mail that can't be told from a receipt
# ---------------------------------------------------------------------------


def test_unclear_mail_stops_a_purge() -> None:
    """Newsletters plus mail nobody can place: only the newsletters may go."""
    d = decide_policy(
        _ai(
            count_total=100,
            has_apple_unsubscribe=True,
            automated_ratio=1.0,
            marketing_count=99,
            unclear_count=1,
        ),
        _ui(source="header", one_click=True),
    )
    assert d.verdict == "keep_subscribed_auto_dispose"
    assert "receipts_not_separable" in d.reasons


def test_only_unclear_mail_is_left_alone() -> None:
    d = decide_policy(
        _ai(count_total=100, automated_ratio=1.0, marketing_count=0, unclear_count=100),
        _ui(source="body"),
    )
    assert d.verdict == "active"
    assert "receipts_not_separable" in d.reasons


def test_mixed_sender_without_clear_newsletters_gets_a_note() -> None:
    d = decide_policy(
        _ai(
            count_total=100, has_transactional=True, marketing_count=0, unclear_count=60
        ),
        _ui(source="header"),
    )
    assert d.verdict == "keep_subscribed_auto_dispose"
    assert "receipts_not_separable" in d.notes
