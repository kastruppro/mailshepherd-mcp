"""Shared pytest fixtures.

We build a synthetic Envelope Index SQLite database that mirrors the
real V10 schema for the columns we depend on. Tests run against this
fixture so they don't need Full Disk Access or a live Apple Mail
install.

The fixture seeds these sender personalities:

* ``noreply@bulky.example`` - newsletter platform, 50 messages, all
  Apple-flagged as automated and as having an unsubscribe URL. Should
  end up at the top of ``triage_table`` with ``unsub_likelihood`` near
  the ceiling.
* ``boss@work.example`` - 4 personal messages, none automated. The
  user has also sent one message TO boss 1 day ago (in real wall-clock
  time) so reply detection picks the sender up with
  ``replied_recent``.
* ``no-reply@stripe.example`` - single transactional message about a
  receipt. Pure low-volume protect material.
* ``elgiganten@email.example`` - *club-mail* case: 20 marketing
  messages plus one "Ordrebekræftelse" subject mixed in. Should land
  in ``protect_list`` with reason ``has_transactional`` even though
  marketing dominates and the sender would otherwise look like junk.
* ``noreply@email.example`` - *bilka-style split* case: a second
  address on the same ``email.example`` domain that only sends order
  confirmations. ``compare_addresses_by_domain("email.example")``
  must return both addresses so the LLM can craft a split policy.
* ``flagged@signals.example`` - 2 messages, one of them has
  ``flagged = 1``. Should land in ``protect_list`` with reason
  ``flagged``.
* ``oldfriend@archive.example`` - 1 archived message; the user
  replied 200 real days ago. Should land in ``protect_list`` with
  reason ``replied_historical`` (not ``replied_recent``).
* ``billing@streaming.example`` - 12 messages spaced ~30 real days
  apart, each with a charge-shaped subject. The canonical
  ``find_recurring_charges`` monthly-cadence fixture.
* ``no_reply@email.apple.example`` - Apple-style high-volume mixed
  sender: 12 monthly iCloud receipts + 4 quarterly Apple One
  receipts + 8 random one-shot App Store purchases. Validates that
  per-(sender, subject_template) grouping isolates each subscription
  stream correctly. Without per-template grouping the median interval
  collapses to noise and no stream is detected.
* ``service@paypal.example`` - seeded under THREE ROWIDs with
  different display-name comments ("PayPal Receipts", "PayPal
  Refunds", "PayPal") plus one casing variant
  (``Service@PayPal.example``). 12 messages spread across all four
  ROWIDs. Apple Mail does this in practice - the absence of a
  UNIQUE constraint on ``addresses.address`` means each new display
  name spawns a fresh row. Every grouped query must collapse these
  back into one logical sender.
* ``marketing@news.bilka.example`` - receipts sit on the bare
  ``bilka.example`` domain via ``noreply@bilka.example`` (10 msgs),
  while marketing lives on the ``news.bilka.example`` subdomain
  (40 msgs). ``compare_addresses_by_domain("bilka.example")`` must
  return BOTH addresses; querying only the bare domain would miss
  the marketing list and break the split-policy story.

The reference ``now`` is grounded in real wall-clock time so that
``_days_since(...)`` produces deterministic values across runs.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailshepherd_mcp.actions import _lock

# The minimum subset of V10 schema we need to exercise queries.py.
# Mirrors columns from the real db, types intentionally loose because
# SQLite doesn't enforce types declared in CREATE TABLE.
_FIXTURE_SCHEMA = """
CREATE TABLE addresses (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    address TEXT COLLATE NOCASE NOT NULL,
    comment TEXT COLLATE BINARY NOT NULL DEFAULT ''
);

CREATE TABLE subjects (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL
);

CREATE TABLE mailboxes (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    total_count INTEGER NOT NULL DEFAULT 0,
    unread_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE messages (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL DEFAULT 0,
    global_message_id INTEGER NOT NULL DEFAULT 0,
    sender INTEGER,
    subject INTEGER NOT NULL,
    subject_prefix TEXT,
    date_sent INTEGER,
    date_received INTEGER,
    mailbox INTEGER NOT NULL,
    flags INTEGER NOT NULL DEFAULT 0,
    read INTEGER NOT NULL DEFAULT 0,
    flagged INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    conversation_id INTEGER NOT NULL DEFAULT 0,
    unsubscribe_type INTEGER,
    list_id_hash INTEGER,
    automated_conversation INTEGER DEFAULT 0
);

CREATE TABLE recipients (
    ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
    message INTEGER NOT NULL,
    address INTEGER NOT NULL,
    type INTEGER,
    position INTEGER
);
"""


_ENV_KEYS = (
    "MAILSHEPHERD_MCP_ROLE",
    "MAILSHEPHERD_MCP_PERMISSIONS",
    "APPLE_MAIL_MCP_ROLE",
    "APPLE_MAIL_MCP_PERMISSIONS",
    "APPLE_MAIL_MCP_LIVE",
)


@pytest.fixture(autouse=True)
def _isolate_permission_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from the default ``reader`` grant, whatever the
    developer's shell exports."""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _isolate_mail_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real lock file: a running server may hold it."""
    monkeypatch.setattr(_lock, "LOCK_PATH", tmp_path / "mail.lock")


@pytest.fixture
def envelope_db(tmp_path: Path) -> Iterator[Path]:
    """Yield path to a freshly-built fixture Envelope Index database."""
    db_path = tmp_path / "Envelope Index"
    conn = sqlite3.connect(db_path)
    conn.executescript(_FIXTURE_SCHEMA)

    inbox_url = "imap://AAAA-BBBB-CCCC/INBOX"
    sent_url = "imap://AAAA-BBBB-CCCC/Sent"
    conn.execute(
        "INSERT INTO mailboxes (ROWID, url, total_count, unread_count) "
        "VALUES (1, ?, 0, 0), (2, ?, 0, 0)",
        (inbox_url, sent_url),
    )

    bulky = _insert_address(conn, "noreply@bulky.example", "Bulky News")
    boss = _insert_address(conn, "boss@work.example", "The Boss")
    stripe = _insert_address(conn, "no-reply@stripe.example", "Stripe Receipts")
    elgiganten = _insert_address(conn, "elgiganten@email.example", "Elgiganten Club")
    elgi_noreply = _insert_address(conn, "noreply@email.example", "Elgiganten Receipts")
    flagged = _insert_address(conn, "flagged@signals.example", "Flag Sender")
    oldfriend = _insert_address(
        conn, "oldfriend@archive.example", "Old Friend (historic reply)"
    )
    streaming = _insert_address(
        conn, "billing@streaming.example", "Streaming Co Billing"
    )
    apple_mixed = _insert_address(
        conn, "no_reply@email.apple.example", "Apple billing (mixed streams)"
    )

    # PayPal: same logical email inserted four times under different
    # ROWIDs (three display-name variants + one case-variant). Real
    # Apple Mail does this whenever the From-header's display name
    # changes. All four ROWIDs must collapse into ONE row in every
    # grouped query.
    paypal_a = _insert_address(conn, "service@paypal.example", "PayPal Receipts")
    paypal_b = _insert_address(conn, "service@paypal.example", "PayPal Refunds")
    paypal_c = _insert_address(conn, "service@paypal.example", "PayPal")
    paypal_d = _insert_address(conn, "Service@PayPal.example", "PayPal (caps)")

    # Bilka split-policy: receipts on the bare domain, marketing on
    # ``news.bilka.example`` subdomain. ``compare_addresses_by_domain
    # ("bilka.example")`` must include BOTH.
    bilka_receipts = _insert_address(conn, "noreply@bilka.example", "Bilka Receipts")
    bilka_marketing = _insert_address(
        conn, "marketing@news.bilka.example", "Bilka Nyheder"
    )

    # Ground "now" in real wall-clock time so _days_since(...) is
    # deterministic regardless of when the test runs.
    now = int(time.time())
    day = 86_400

    # 50 newsletter messages, all unread, all automated, all unsub-tagged.
    bulky_subject = _insert_subject(conn, "This week in Bulky")
    for i in range(50):
        _insert_message(
            conn,
            sender=bulky,
            subject=bulky_subject,
            mailbox=1,
            date_received=now - (i * day),
            read=0,
            automated=1,
            unsubscribe_type=2,
        )

    # 4 boss messages, mix of read/unread, never automated, one with
    # invoice subject so find_buried_important picks it up.
    boss_subjects = [
        _insert_subject(conn, "Status update"),
        _insert_subject(conn, "Re: roadmap discussion"),
        _insert_subject(conn, "Invoice for May consulting"),
        _insert_subject(conn, "Quick question"),
    ]
    for i, subj in enumerate(boss_subjects):
        _insert_message(
            conn,
            sender=boss,
            subject=subj,
            mailbox=1,
            date_received=now - (i * day * 7),
            read=1 if i > 0 else 0,
            automated=0,
            unsubscribe_type=0,
        )

    # The user has replied to boss - seed a Sent-mailbox message whose
    # recipient is the boss address.
    reply_subj = _insert_subject(conn, "Re: Status update")
    sent_msg_id = _insert_message(
        conn,
        sender=boss,  # sender field unused for Sent-mailbox messages
        subject=reply_subj,
        mailbox=2,  # Sent
        date_received=now - day,
        read=1,
        automated=0,
        unsubscribe_type=0,
    )
    conn.execute(
        "INSERT INTO recipients (message, address, type, position) VALUES (?, ?, 1, 0)",
        (sent_msg_id, boss),
    )

    # 1 stripe receipt - pure transactional outlier.
    receipt_subj = _insert_subject(conn, "Your invoice 4242 is ready")
    _insert_message(
        conn,
        sender=stripe,
        subject=receipt_subj,
        mailbox=1,
        date_received=now - day,
        read=0,
        automated=0,
        unsubscribe_type=0,
    )

    # Club-mail case: 20 marketing messages + 1 order confirmation.
    market_subj = _insert_subject(conn, "Tilbud denne uge — Spar 30%")
    order_subj = _insert_subject(conn, "Ordrebekræftelse #12345")
    for i in range(20):
        _insert_message(
            conn,
            sender=elgiganten,
            subject=market_subj,
            mailbox=1,
            date_received=now - (i * day),
            read=0,
            automated=1,
            unsubscribe_type=2,
        )
    _insert_message(
        conn,
        sender=elgiganten,
        subject=order_subj,
        mailbox=1,
        date_received=now - (30 * day),
        read=1,
        automated=1,
        unsubscribe_type=0,
    )

    # Flagged sender: 2 messages, one flagged.
    flag_subj1 = _insert_subject(conn, "Generic update")
    flag_subj2 = _insert_subject(conn, "Important thing")
    _insert_message(
        conn,
        sender=flagged,
        subject=flag_subj1,
        mailbox=1,
        date_received=now - (2 * day),
        read=1,
        automated=0,
        unsubscribe_type=0,
    )
    _insert_message(
        conn,
        sender=flagged,
        subject=flag_subj2,
        mailbox=1,
        date_received=now - day,
        read=0,
        automated=0,
        unsubscribe_type=0,
        flagged=1,
    )

    # Elgiganten split-policy case: a second from-address on the same
    # `email.example` domain that ONLY sends order confirmations. With
    # elgiganten@email.example sending mostly marketing, this lets us
    # exercise `compare_addresses_by_domain("email.example")` and the
    # bilka-style "two addresses, two policies" scenario.
    elgi_receipt_subj = _insert_subject(conn, "Ordrebekræftelse #99001")
    for i in range(3):
        _insert_message(
            conn,
            sender=elgi_noreply,
            subject=elgi_receipt_subj,
            mailbox=1,
            date_received=now - ((10 + i * 40) * day),
            read=1,
            automated=1,
            unsubscribe_type=0,
        )

    # Historic-reply sender: one archived inbound message + one Sent
    # reply dated 200 real days ago. Drives the `replied_historical`
    # protect-list reason and exercises `last_reply_days` recency
    # splitting (200 > REPLIED_RECENT_DAYS=90).
    old_inbound = _insert_subject(conn, "Long time no see")
    _insert_message(
        conn,
        sender=oldfriend,
        subject=old_inbound,
        mailbox=1,
        date_received=now - (210 * day),
        read=1,
        automated=0,
        unsubscribe_type=0,
    )
    old_reply_subj = _insert_subject(conn, "Re: Long time no see")
    old_sent_id = _insert_message(
        conn,
        sender=oldfriend,  # sender field unused for Sent messages
        subject=old_reply_subj,
        mailbox=2,  # Sent
        date_received=now - (200 * day),
        read=1,
        automated=0,
        unsubscribe_type=0,
    )
    conn.execute(
        "INSERT INTO recipients (message, address, type, position) VALUES (?, ?, 1, 0)",
        (old_sent_id, oldfriend),
    )

    # Monthly subscription: 12 messages spaced 30 days apart with
    # charge-shaped subjects. The canonical find_recurring_charges
    # fixture. Most recent message is 5 days old so days_since_last is
    # small (subscription still active).
    sub_subjects = [
        _insert_subject(conn, f"Receipt from Streaming Co #{1000 + i}")
        for i in range(12)
    ]
    for i, subj in enumerate(sub_subjects):
        # i=0 → 335 days ago, i=11 → 5 days ago.
        _insert_message(
            conn,
            sender=streaming,
            subject=subj,
            mailbox=1,
            date_received=now - ((335 - i * 30) * day),
            read=1,
            automated=1,
            unsubscribe_type=0,
        )

    # Apple-style mixed sender: ONE address, THREE distinct streams.
    #
    # Stream A - 12 monthly iCloud receipts, ~30 days apart. Must be
    #   detected as a "monthly" stream.
    # Stream B - 4 quarterly Apple One receipts, ~90 days apart. Must
    #   be detected as a "quarterly" stream.
    # Stream C - 8 ad-hoc App Store purchase receipts at random
    #   intervals over the past 700 days. Must NOT be detected (no
    #   recognisable cadence) - they're noise that previously poisoned
    #   sender-level grouping.
    for i in range(12):
        subj = _insert_subject(conn, f"Your iCloud+ receipt #{4200 + i}")
        _insert_message(
            conn,
            sender=apple_mixed,
            subject=subj,
            mailbox=1,
            date_received=now - ((360 - i * 30) * day),
            read=1,
            automated=1,
            unsubscribe_type=0,
        )
    for i in range(4):
        subj = _insert_subject(conn, f"Your Apple One receipt #{900 + i}")
        _insert_message(
            conn,
            sender=apple_mixed,
            subject=subj,
            mailbox=1,
            date_received=now - ((280 - i * 90) * day),
            read=1,
            automated=1,
            unsubscribe_type=0,
        )
    # Random-spaced one-shots - these match the charge pattern
    # (Receipt/Invoice) but have no cadence. Deliberately picked so the
    # median interval (~132 days) falls outside every cadence bucket so
    # the template is *not* mis-classified as quarterly.
    appstore_offsets = [600, 587, 410, 92, 5]
    for i, offset in enumerate(appstore_offsets):
        subj = _insert_subject(conn, f"App Store receipt - Order {1000 + i}")
        _insert_message(
            conn,
            sender=apple_mixed,
            subject=subj,
            mailbox=1,
            date_received=now - (offset * day),
            read=1,
            automated=1,
            unsubscribe_type=0,
        )

    # PayPal: 12 messages spread across 4 ROWIDs. Counts must roll up
    # to a single sender bucket (12 total) instead of being split into
    # 3+3+3+3.
    paypal_subj_receipt = _insert_subject(conn, "Receipt for your payment")
    paypal_subj_refund = _insert_subject(conn, "You have a refund")
    paypal_subj_invoice = _insert_subject(conn, "Invoice from Foo Bar Ltd")
    for i, rowid in enumerate([paypal_a, paypal_b, paypal_c, paypal_d]):
        for j, subj in enumerate(
            [paypal_subj_receipt, paypal_subj_refund, paypal_subj_invoice]
        ):
            _insert_message(
                conn,
                sender=rowid,
                subject=subj,
                mailbox=1,
                date_received=now - ((i * 30 + j * 3 + 1) * day),
                read=0,
                automated=1,
                unsubscribe_type=0,
            )

    # Bilka split-policy: 10 receipts on bare domain, 40 marketing on
    # subdomain.
    bilka_receipt_subj = _insert_subject(conn, "Receipt from Bilka One Stop")
    bilka_market_subj = _insert_subject(conn, "Ugens tilbud i Bilka")
    for i in range(10):
        _insert_message(
            conn,
            sender=bilka_receipts,
            subject=bilka_receipt_subj,
            mailbox=1,
            date_received=now - ((i + 1) * 14 * day),
            read=0,
            automated=1,
            unsubscribe_type=0,
        )
    for i in range(40):
        _insert_message(
            conn,
            sender=bilka_marketing,
            subject=bilka_market_subj,
            mailbox=1,
            date_received=now - (i * day),
            read=0,
            automated=1,
            unsubscribe_type=2,
        )

    conn.commit()
    conn.close()
    yield db_path


def _insert_address(conn: sqlite3.Connection, address: str, comment: str) -> int:
    cur = conn.execute(
        "INSERT INTO addresses (address, comment) VALUES (?, ?)",
        (address, comment),
    )
    return int(cur.lastrowid)


def _insert_subject(conn: sqlite3.Connection, subject: str) -> int:
    cur = conn.execute("INSERT INTO subjects (subject) VALUES (?)", (subject,))
    return int(cur.lastrowid)


def _insert_message(
    conn: sqlite3.Connection,
    *,
    sender: int,
    subject: int,
    mailbox: int,
    date_received: int,
    read: int,
    automated: int,
    unsubscribe_type: int,
    flagged: int = 0,
) -> int:
    cur = conn.execute(
        "INSERT INTO messages (sender, subject, mailbox, date_received, "
        "date_sent, read, flagged, deleted, automated_conversation, "
        "unsubscribe_type, global_message_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
        (
            sender,
            subject,
            mailbox,
            date_received,
            date_received,
            read,
            flagged,
            automated,
            unsubscribe_type,
            date_received,  # global_message_id placeholder
        ),
    )
    return int(cur.lastrowid)
