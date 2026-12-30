"""Tests for ``sample_messages_for_sender`` - picks .emlx candidates."""

from __future__ import annotations

from pathlib import Path

from mailshepherd_mcp.db import connect
from mailshepherd_mcp.db.queries import sample_messages_for_sender


def test_sample_messages_returns_unread_first(envelope_db: Path) -> None:
    """The bulky newsletter has 50 unread messages - sampling should
    return the most recent unread ones first."""
    with connect(envelope_db) as conn:
        samples = sample_messages_for_sender(conn, "noreply@bulky.example", n=3)

    assert len(samples) == 3
    # All bulky messages are unread; samples should be in date-desc order.
    timestamps = [s.date_received for s in samples]
    assert timestamps == sorted(timestamps, reverse=True)
    # mailbox_url must be present so the locator can narrow the walk.
    for s in samples:
        assert s.mailbox_url.endswith("/INBOX")


def test_sample_messages_respects_multi_rowid_addresses(
    envelope_db: Path,
) -> None:
    """PayPal is seeded under 4 ROWIDs - sampling must span all of them."""
    with connect(envelope_db) as conn:
        samples = sample_messages_for_sender(conn, "service@paypal.example", n=12)
    # 12 paypal messages total across 4 ROWIDs.
    assert len(samples) == 12


def test_sample_messages_case_insensitive(envelope_db: Path) -> None:
    """Lookup must match regardless of casing - Apple Mail's
    addresses table uses NOCASE collation."""
    with connect(envelope_db) as conn:
        a = sample_messages_for_sender(conn, "service@paypal.example", n=3)
        b = sample_messages_for_sender(conn, "Service@PayPal.Example", n=3)
    assert len(a) == len(b) == 3


def test_sample_messages_unknown_sender_returns_empty(
    envelope_db: Path,
) -> None:
    with connect(envelope_db) as conn:
        samples = sample_messages_for_sender(conn, "ghost@nowhere.example", n=3)
    assert samples == []


def test_sample_messages_respects_n_limit(envelope_db: Path) -> None:
    with connect(envelope_db) as conn:
        samples = sample_messages_for_sender(conn, "noreply@bulky.example", n=5)
    assert len(samples) == 5
