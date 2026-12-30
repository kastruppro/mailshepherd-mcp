"""Tests for ``mailshepherd_mcp.db.queries`` against a fixture DB."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from mailshepherd_mcp.db import connect, probe_schema
from mailshepherd_mcp.db.queries import (
    analyze_sender,
    compare_addresses_by_domain,
    find_buried_important,
    find_recurring_charges,
    list_accounts,
    list_mailboxes,
    messages_for_sender_bulk,
    protect_list,
    sample_messages_for_sender,
    triage_table,
)

# ---------------------------------------------------------------------------
# E (review): the sample_subject subquery must respect mailbox scope.
# A minimal two-mailbox DB where a sender's globally-latest message lives in
# a DIFFERENT mailbox than the one being scoped - so an unscoped subquery
# pulls the WRONG subject.
# ---------------------------------------------------------------------------
_E_SCHEMA = """
CREATE TABLE addresses (ROWID INTEGER PRIMARY KEY, address TEXT NOT NULL);
CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT NOT NULL);
CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT NOT NULL);
CREATE TABLE messages (
    ROWID INTEGER PRIMARY KEY,
    sender INTEGER, subject INTEGER NOT NULL, mailbox INTEGER NOT NULL,
    date_received INTEGER, deleted INTEGER NOT NULL DEFAULT 0,
    read INTEGER NOT NULL DEFAULT 0, flagged INTEGER NOT NULL DEFAULT 0,
    unsubscribe_type INTEGER, automated_conversation INTEGER DEFAULT 0
);
CREATE TABLE recipients (
    ROWID INTEGER PRIMARY KEY, message INTEGER NOT NULL,
    address INTEGER NOT NULL, type INTEGER, position INTEGER
);
"""


@pytest.fixture
def cross_mailbox_db(tmp_path: Path) -> Path:
    """Sender whose newest message sits OUTSIDE the scoped mailbox.

    ``invoices@vendor.example`` has a high-signal "Invoice ..." subject in
    INBOX (older) and a non-signal "Weekly newsletter" subject in Archive
    (newer / globally latest). When ``find_buried_important`` is scoped to
    INBOX, the sample subject must come from INBOX (the invoice) - not the
    globally-latest Archive newsletter.
    """
    db_path = tmp_path / "Envelope Index"
    conn = sqlite3.connect(db_path)
    conn.executescript(_E_SCHEMA)
    conn.execute(
        "INSERT INTO mailboxes (ROWID, url) VALUES "
        "(1, 'imap://U/INBOX'), (3, 'imap://U/Archive')"
    )
    conn.execute(
        "INSERT INTO addresses (ROWID, address) VALUES (1, ?)",
        ("invoices@vendor.example",),
    )
    conn.execute(
        "INSERT INTO subjects (ROWID, subject) VALUES (1, ?), (2, ?)",
        ("Invoice 100 is ready", "Weekly newsletter digest"),
    )
    now = int(time.time())
    day = 86_400
    conn.executemany(
        "INSERT INTO messages (sender, subject, mailbox, date_received, deleted) "
        "VALUES (?, ?, ?, ?, 0)",
        [
            (1, 1, 1, now - 10 * day),  # INBOX: invoice, older
            (1, 2, 3, now - 1 * day),  # Archive: newsletter, globally latest
        ],
    )
    conn.commit()
    conn.close()
    return db_path


def test_find_buried_important_sample_subject_respects_mailbox_scope(
    cross_mailbox_db: Path,
) -> None:
    """The sample_subject subquery is mailbox-scoped (review E).

    Pre-fix the subquery ignored ``{mb_clause}`` and returned the sender's
    globally-latest subject (the Archive newsletter), which fails the
    high-signal filter → the buried invoice in INBOX was dropped. Scoped,
    the subquery returns the INBOX invoice and the sender surfaces.
    """
    with connect(cross_mailbox_db) as conn:
        rows = find_buried_important(
            conn, mailbox="INBOX", window_days=90, max_count_per_sender=100
        )
    vendor = [r for r in rows if r.sender == "invoices@vendor.example"]
    assert len(vendor) == 1, (
        "the buried INBOX invoice must surface; pre-fix the unscoped "
        "subquery sampled the Archive newsletter and filtered it out"
    )
    assert vendor[0].sample_subject == "Invoice 100 is ready"


def test_protect_list_sample_subject_respects_mailbox_scope(
    cross_mailbox_db: Path,
) -> None:
    """``protect_list``'s sample_subject subquery is mailbox-scoped too
    (review E - same fix, second call site).

    The vendor qualifies via its INBOX invoice. Scoped to INBOX, the
    sample must be that invoice - not the globally-latest Archive
    newsletter an unscoped subquery would return.
    """
    with connect(cross_mailbox_db) as conn:
        rows = protect_list(
            conn, mailbox="INBOX", window_days=3650, low_volume_threshold=5
        )
    vendor = [r for r in rows if r.sender == "invoices@vendor.example"]
    assert len(vendor) == 1
    assert vendor[0].sample_subject == "Invoice 100 is ready"


def test_compare_addresses_by_domain_sample_subject_respects_mailbox_scope(
    cross_mailbox_db: Path,
) -> None:
    """``compare_addresses_by_domain``'s sample_subject subquery is
    mailbox-scoped (review E - third call site).

    Scoped to INBOX, the vendor's sample must be the INBOX invoice, not
    the newer Archive newsletter the unscoped subquery would surface.
    """
    with connect(cross_mailbox_db) as conn:
        rows = compare_addresses_by_domain(
            conn, "vendor.example", mailbox="INBOX", window_days=3650
        )
    vendor = [r for r in rows if r.sender == "invoices@vendor.example"]
    assert len(vendor) == 1
    assert vendor[0].sample_subject == "Invoice 100 is ready"


def test_probe_schema_ok(envelope_db: Path) -> None:
    """Fixture schema satisfies our required-columns check."""
    with connect(envelope_db) as conn:
        schema = probe_schema(conn)
    assert "messages" in schema
    assert "unsubscribe_type" in schema["messages"]
    assert "automated_conversation" in schema["messages"]


def test_list_accounts_groups_by_uuid(envelope_db: Path) -> None:
    """All fixture mailboxes share one UUID → exactly one account."""
    with connect(envelope_db) as conn:
        accounts = list_accounts(conn)
    assert len(accounts) == 1
    assert accounts[0].scheme == "imap"
    assert accounts[0].uuid == "AAAA-BBBB-CCCC"
    assert accounts[0].mailbox_count == 2
    assert accounts[0].account_id == "imap:AAAA-BBBB-CCCC"


def test_list_mailboxes_filter_by_account(envelope_db: Path) -> None:
    """Filtering by ``account_id`` keeps only matching mailboxes."""
    with connect(envelope_db) as conn:
        all_boxes = list_mailboxes(conn)
        scoped = list_mailboxes(conn, account_id="imap:AAAA-BBBB-CCCC")
        missing = list_mailboxes(conn, account_id="imap:does-not-exist")
    assert len(all_boxes) == 2
    assert {mb.name for mb in all_boxes} == {"INBOX", "Sent"}
    assert len(scoped) == 2
    assert missing == []


def test_triage_table_ranks_bulky_first(envelope_db: Path) -> None:
    """The 50-message newsletter sender wins; boss sneaks in with 4."""
    with connect(envelope_db) as conn:
        rows = triage_table(conn, min_count=3)

    senders = [r.sender for r in rows]
    assert senders[0] == "noreply@bulky.example"
    assert "boss@work.example" in senders
    # Stripe has only 1 message, below min_count → excluded.
    assert "no-reply@stripe.example" not in senders

    bulky = rows[0]
    assert bulky.count_total == 50
    assert bulky.count_unread == 50
    assert bulky.has_unsubscribe is True
    assert bulky.automated_ratio == 1.0
    # 0.55 (has_unsub) + 0.25 * 1.0 (automated) + 0.10 (noreply local)
    # = 0.90.
    assert bulky.unsub_likelihood == pytest.approx(0.90, abs=0.01)
    assert bulky.sample_subject == "This week in Bulky"


def test_triage_table_unread_only(envelope_db: Path) -> None:
    """``unread_only=True`` collapses boss (only 1/4 unread) to 1 row."""
    with connect(envelope_db) as conn:
        rows = triage_table(conn, min_count=1, unread_only=True)
    boss = next(r for r in rows if r.sender == "boss@work.example")
    assert boss.count_unread == 1
    assert boss.count_total == 1  # filtered to unread


def test_triage_table_respects_min_count(envelope_db: Path) -> None:
    """``min_count=1`` includes Stripe; ``min_count=25`` drops everyone but Bulky."""
    with connect(envelope_db) as conn:
        small = triage_table(conn, min_count=1)
        big = triage_table(conn, min_count=25)
    assert {r.sender for r in small} >= {
        "noreply@bulky.example",
        "boss@work.example",
        "no-reply@stripe.example",
        "elgiganten@email.example",
    }
    # Bulky (50) and Bilka marketing (40) are the only senders at or
    # above 25 messages.
    assert {r.sender for r in big} == {
        "noreply@bulky.example",
        "marketing@news.bilka.example",
    }


def test_find_buried_important_catches_invoice_subjects(
    envelope_db: Path,
) -> None:
    """Boss's invoice email and Stripe receipt land in the protect list."""
    with connect(envelope_db) as conn:
        rows = find_buried_important(conn, window_days=365, max_count_per_sender=10)
    found = {r.sender for r in rows}
    assert "no-reply@stripe.example" in found
    # boss has 4 msgs > max_count_per_sender default, but our test
    # passed 10 - so boss qualifies and the most recent subject is
    # "Status update" (not invoice). The invoice is older, not the
    # latest, so boss won't match. That's the documented behavior:
    # ``sample_subject`` is the most recent subject only.
    boss_rows = [r for r in rows if r.sender == "boss@work.example"]
    assert boss_rows == []  # latest subject is "Status update"

    stripe_row = next(r for r in rows if r.sender == "no-reply@stripe.example")
    assert "invoice" in stripe_row.sample_subject.lower()


def test_find_buried_important_drops_bulk_senders(
    envelope_db: Path,
) -> None:
    """Bulky (50 messages) never makes the protect list."""
    with connect(envelope_db) as conn:
        rows = find_buried_important(conn, window_days=365, max_count_per_sender=2)
    assert all(r.sender != "noreply@bulky.example" for r in rows)


# ---------------------------------------------------------------------------
# analyze_sender
# ---------------------------------------------------------------------------


def test_analyze_sender_unknown_returns_none(envelope_db: Path) -> None:
    """Unknown address → ``None``, not an empty dataclass."""
    with connect(envelope_db) as conn:
        result = analyze_sender(conn, "nobody@nowhere.example")
    assert result is None


def test_analyze_sender_bulky_pure_marketing(envelope_db: Path) -> None:
    """Bulky sender: 50 marketing subjects, no categories matched."""
    with connect(envelope_db) as conn:
        result = analyze_sender(conn, "noreply@bulky.example")
    assert result is not None
    assert result.count_total == 50
    assert result.count_unread == 50
    assert result.category_counts == {}  # no protect categories
    assert result.marketing_count == 50
    assert result.has_apple_unsubscribe is True
    assert result.automated_ratio == 1.0
    assert result.has_replied is False


def test_analyze_sender_boss_detects_reply_and_transactional(
    envelope_db: Path,
) -> None:
    """Boss: 4 inbound + 1 outbound. Reply detected, invoice categorised."""
    with connect(envelope_db) as conn:
        result = analyze_sender(conn, "boss@work.example", sample_n=5)
    assert result is not None
    # 4 boss messages in INBOX + 1 in Sent (sender field is also boss
    # in the fixture, hence count_total = 5 when mailbox=None).
    assert result.count_total == 5
    assert result.has_replied is True
    assert result.reply_count == 1
    # "Re: ..." subjects → personal; "Invoice for May consulting" →
    # transactional.
    assert "personal" in result.category_counts
    assert "transactional" in result.category_counts
    assert any("invoice" in s.lower() for s in result.category_samples["transactional"])


def test_analyze_sender_mailbox_scope(envelope_db: Path) -> None:
    """``mailbox="INBOX"`` filters out the seeded Sent-mailbox reply."""
    with connect(envelope_db) as conn:
        inbox_only = analyze_sender(conn, "boss@work.example", mailbox="INBOX")
    assert inbox_only is not None
    assert inbox_only.count_total == 4
    # Reply detection always spans Sent regardless of mailbox scope.
    assert inbox_only.has_replied is True


def test_analyze_sender_elgiganten_club_mail(envelope_db: Path) -> None:
    """Elgiganten: 20 marketing + 1 order - the club-mail case."""
    with connect(envelope_db) as conn:
        result = analyze_sender(conn, "elgiganten@email.example")
    assert result is not None
    assert result.count_total == 21
    assert result.category_counts.get("transactional", 0) == 1
    assert result.marketing_count == 20
    assert any(
        "ordrebek" in s.lower() for s in result.category_samples["transactional"]
    )


def test_analyze_sender_samples_capped(envelope_db: Path) -> None:
    """``sample_n`` is respected - Boss has 1 transactional subject."""
    with connect(envelope_db) as conn:
        result = analyze_sender(conn, "boss@work.example", sample_n=10)
    assert result is not None
    assert len(result.category_samples["transactional"]) == 1


# ---------------------------------------------------------------------------
# protect_list
# ---------------------------------------------------------------------------


def test_protect_list_includes_all_signals(envelope_db: Path) -> None:
    """Protect list catches replied, flagged, low-vol-tx, and club-mail."""
    with connect(envelope_db) as conn:
        rows = protect_list(conn, window_days=365)
    by_sender = {r.sender: r for r in rows}

    assert "boss@work.example" in by_sender
    boss = by_sender["boss@work.example"]
    # Boss's seeded Sent reply is 1 day old ⇒ recent, not historical.
    assert "replied_recent" in boss.reasons
    assert "replied_historical" not in boss.reasons
    assert boss.last_reply_days is not None
    assert boss.last_reply_days <= 7

    assert "flagged@signals.example" in by_sender
    assert "flagged" in by_sender["flagged@signals.example"].reasons

    assert "no-reply@stripe.example" in by_sender
    assert "low_volume_transactional" in by_sender["no-reply@stripe.example"].reasons

    # The club-mail case - the headline requirement.
    assert "elgiganten@email.example" in by_sender
    el = by_sender["elgiganten@email.example"]
    assert "has_transactional" in el.reasons
    # 21 messages > low_volume_threshold=5 → must NOT also carry the
    # low_volume_transactional reason.
    assert "low_volume_transactional" not in el.reasons


def test_protect_list_splits_historic_reply(envelope_db: Path) -> None:
    """Old-reply sender lands with ``replied_historical``, not ``replied_recent``."""
    with connect(envelope_db) as conn:
        rows = protect_list(conn, window_days=365)
    by_sender = {r.sender: r for r in rows}
    assert "oldfriend@archive.example" in by_sender
    old = by_sender["oldfriend@archive.example"]
    assert "replied_historical" in old.reasons
    assert "replied_recent" not in old.reasons
    assert old.last_reply_days is not None
    assert old.last_reply_days > 90


def test_protect_list_excludes_pure_bulk(envelope_db: Path) -> None:
    """Bulky (pure marketing, never replied) doesn't qualify."""
    with connect(envelope_db) as conn:
        rows = protect_list(conn, window_days=365)
    assert all(r.sender != "noreply@bulky.example" for r in rows)


def test_protect_list_flagged_ranks_highest(envelope_db: Path) -> None:
    """Flagged messages outrank everything else (ORDER BY weight)."""
    with connect(envelope_db) as conn:
        rows = protect_list(conn, window_days=365)
    assert rows[0].sender == "flagged@signals.example"


# ---------------------------------------------------------------------------
# compare_addresses_by_domain
# ---------------------------------------------------------------------------


def test_compare_addresses_by_domain_splits_elgiganten(envelope_db: Path) -> None:
    """Two addresses on ``email.example`` are returned side-by-side."""
    with connect(envelope_db) as conn:
        rows = compare_addresses_by_domain(conn, "email.example")
    by_addr = {r.sender: r for r in rows}
    assert "elgiganten@email.example" in by_addr
    assert "noreply@email.example" in by_addr

    marketing = by_addr["elgiganten@email.example"]
    receipts = by_addr["noreply@email.example"]

    # The marketing address is the higher-volume one and must rank first.
    assert rows[0].sender == "elgiganten@email.example"
    # The receipts address must carry has_transactional;
    # "Ordrebekræftelse" matches the transactional pattern via "ordrebek".
    assert receipts.has_transactional is True
    # Even the marketing address carries one Ordrebekræftelse in the
    # fixture, so it too flags as has_transactional - the headline
    # split-policy signal lives in local_part + count balance, not
    # has_transactional alone.
    assert marketing.has_transactional is True
    assert marketing.count_total > receipts.count_total
    assert receipts.local_part == "noreply"


def test_compare_addresses_by_domain_leading_at_is_stripped(
    envelope_db: Path,
) -> None:
    """``@bilka.dk`` and ``bilka.dk`` produce identical results."""
    with connect(envelope_db) as conn:
        bare = compare_addresses_by_domain(conn, "email.example")
        atted = compare_addresses_by_domain(conn, "@email.example")
    assert [r.sender for r in bare] == [r.sender for r in atted]


def test_compare_addresses_by_domain_unknown_domain(envelope_db: Path) -> None:
    """Unknown domain → empty list, not an error."""
    with connect(envelope_db) as conn:
        rows = compare_addresses_by_domain(conn, "does-not-exist.example")
    assert rows == []


def test_compare_addresses_by_domain_includes_subdomains(envelope_db: Path) -> None:
    """Querying ``bilka.example`` must return the marketing list at the
    ``news.bilka.example`` subdomain. Without subdomain matching the
    user can't see the split-policy possibility."""
    with connect(envelope_db) as conn:
        rows = compare_addresses_by_domain(conn, "bilka.example")
    by_addr = {r.sender: r for r in rows}
    assert "noreply@bilka.example" in by_addr, "bare-domain receipts must match"
    assert "marketing@news.bilka.example" in by_addr, (
        "subdomain marketing list must match - this is the bug that "
        "prompted the subdomain-matching fix"
    )
    receipts = by_addr["noreply@bilka.example"]
    marketing = by_addr["marketing@news.bilka.example"]
    # Subdomain has higher count → ranks first.
    assert rows[0].sender == "marketing@news.bilka.example"
    assert marketing.count_total == 40
    assert receipts.count_total == 10


def test_compare_addresses_by_domain_does_not_match_lookalike_domain(
    envelope_db: Path,
) -> None:
    """``bilka.example`` must NOT match ``notbilka.example`` if such a
    domain existed. The two LIKE patterns are written to avoid the
    ``notdomain`` false-positive."""
    # We don't have a notbilka.example seeded, so use ka.example as a
    # suffix-but-not-subdomain probe instead. ``compare_addresses_by_
    # domain("ka.example")`` must NOT pull in addresses at bilka.example.
    with connect(envelope_db) as conn:
        rows = compare_addresses_by_domain(conn, "ka.example")
    senders = {r.sender for r in rows}
    assert "noreply@bilka.example" not in senders
    assert "marketing@news.bilka.example" not in senders


# ---------------------------------------------------------------------------
# Address dedup across all grouped queries - the "paypal twice" bug
# ---------------------------------------------------------------------------


def test_triage_table_dedupes_multi_rowid_address(envelope_db: Path) -> None:
    """PayPal lives under 4 ROWIDs but must appear as ONE row."""
    with connect(envelope_db) as conn:
        rows = triage_table(conn, min_count=3)
    paypal = [r for r in rows if r.sender == "service@paypal.example"]
    assert len(paypal) == 1, (
        "service@paypal.example was inserted under 4 ROWIDs; triage_table "
        "must collapse them into one bucket - splitting the count across "
        "rows is the bug the user observed in protect_list"
    )
    assert paypal[0].count_total == 12  # 4 ROWIDs × 3 messages each


def test_protect_list_dedupes_multi_rowid_address(envelope_db: Path) -> None:
    """PayPal's 4 ROWIDs must collapse to ONE protect-list row."""
    with connect(envelope_db) as conn:
        rows = protect_list(conn, window_days=365)
    paypal = [r for r in rows if r.sender == "service@paypal.example"]
    assert len(paypal) == 1
    assert paypal[0].count_total == 12


def test_compare_addresses_by_domain_dedupes_multi_rowid(
    envelope_db: Path,
) -> None:
    """PayPal's 4 ROWIDs collapse to ONE row when scanning paypal.example."""
    with connect(envelope_db) as conn:
        rows = compare_addresses_by_domain(conn, "paypal.example")
    paypal = [r for r in rows if r.sender == "service@paypal.example"]
    assert len(paypal) == 1, "the bug: was returning 3 rows pre-fix"
    assert paypal[0].count_total == 12


def test_analyze_sender_dedupes_multi_rowid(envelope_db: Path) -> None:
    """analyze_sender on the PayPal address must aggregate all 4 ROWIDs."""
    with connect(envelope_db) as conn:
        # Use a mixed-case form to also verify case-insensitive lookup.
        result = analyze_sender(conn, "Service@PayPal.example")
    assert result is not None
    assert result.count_total == 12, (
        "must aggregate across all ROWIDs for this email - picking just "
        "one ROWID silently undercounts the sender's history"
    )
    assert "transactional" in result.category_counts


# ---------------------------------------------------------------------------
# find_recurring_charges
# ---------------------------------------------------------------------------


def test_find_recurring_charges_detects_monthly_subscription(
    envelope_db: Path,
) -> None:
    """Streaming sender with 12 monthly receipts is classified ``monthly``."""
    with connect(envelope_db) as conn:
        rows = find_recurring_charges(conn, window_days=730)
    streaming = next((r for r in rows if r.sender == "billing@streaming.example"), None)
    assert streaming is not None, "monthly subscription must be detected"
    assert streaming.cadence_label == "monthly"
    assert 25.0 <= streaming.cadence_days <= 35.0
    assert streaming.occurrence_count == 12
    assert streaming.regularity >= 0.9  # 30-day-exact fixture → near-perfect
    assert streaming.days_since_last <= 10  # most recent was 5 days ago
    # Subject digits collapse to "#" - all 12 receipt subjects bucket into
    # one template even though each carries a unique receipt number.
    assert "#" in streaming.subject_template
    assert "receipt from streaming co" in streaming.subject_template


def test_find_recurring_charges_isolates_mixed_streams_per_sender(
    envelope_db: Path,
) -> None:
    """Apple-style sender's monthly+quarterly streams are detected separately.

    This is the bug that motivated the per-(sender, template) grouping:
    the Apple-style fixture carries an iCloud monthly stream (12 msgs),
    an Apple One quarterly stream (4 msgs), and an App Store one-shot
    stream (5 random-interval msgs) all from ONE address. Sender-level
    grouping would have averaged all 21 timestamps into noise. Per-
    template grouping must pull the two real streams apart.
    """
    with connect(envelope_db) as conn:
        rows = find_recurring_charges(conn, window_days=730)
    apple_rows = [r for r in rows if r.sender == "no_reply@email.apple.example"]
    by_cadence = {r.cadence_label: r for r in apple_rows}

    # Monthly iCloud stream - 12 receipts every 30 days.
    assert "monthly" in by_cadence, (
        "iCloud monthly stream must be detected separately from the "
        "noise of App Store one-shots on the same sender"
    )
    monthly = by_cadence["monthly"]
    assert monthly.occurrence_count == 12
    assert "icloud" in monthly.subject_template.lower()

    # Quarterly Apple One stream - 4 receipts every 90 days.
    assert "quarterly" in by_cadence
    quarterly = by_cadence["quarterly"]
    assert quarterly.occurrence_count == 4
    assert "apple one" in quarterly.subject_template.lower()

    # The two streams must be distinct templates.
    assert monthly.subject_template != quarterly.subject_template


def test_find_recurring_charges_skips_irregular_template(
    envelope_db: Path,
) -> None:
    """The Apple-style App Store one-shots stay out of results.

    The 5 randomly-spaced App Store receipts share a subject template
    (``"app store receipt - order #"``) but their median interval
    falls outside every cadence bucket, so they must NOT show up.
    """
    with connect(envelope_db) as conn:
        rows = find_recurring_charges(conn, window_days=730)
    apple_rows = [
        r
        for r in rows
        if r.sender == "no_reply@email.apple.example"
        and "app store" in r.subject_template.lower()
    ]
    assert apple_rows == []


def test_find_recurring_charges_skips_low_volume(envelope_db: Path) -> None:
    """Stripe's 1 receipt must not be classified as recurring."""
    with connect(envelope_db) as conn:
        rows = find_recurring_charges(conn, window_days=730, min_occurrences=3)
    assert all(r.sender != "no-reply@stripe.example" for r in rows)


def test_find_recurring_charges_skips_marketing(envelope_db: Path) -> None:
    """Bulky's 50 newsletter subjects don't match the charge pattern."""
    with connect(envelope_db) as conn:
        rows = find_recurring_charges(conn, window_days=730)
    assert all(r.sender != "noreply@bulky.example" for r in rows)


def test_find_recurring_charges_collapses_address_casing_variants(
    envelope_db: Path,
) -> None:
    """Multi-ROWID + casing variants of one address must group as ONE
    sender.

    PayPal's receipt stream is seeded across four ``addresses`` ROWIDs -
    three ``service@paypal.example`` display-name variants plus one
    ``Service@PayPal.example`` casing variant - at exact 30-day spacing.
    Grouping on raw ``a.address`` splits the casing variant into its own
    1-occurrence shard (dropped below ``min_occurrences``), so the stream
    reports only 3. Normalising on ``lower(address)`` collapses all four
    → 4 occurrences under the lowercased sender.
    """
    with connect(envelope_db) as conn:
        rows = find_recurring_charges(conn, window_days=730)
    receipt = next(
        (
            r
            for r in rows
            if r.sender == "service@paypal.example"
            and "receipt for your payment" in r.subject_template.lower()
        ),
        None,
    )
    assert receipt is not None, "PayPal receipt stream must be detected"
    assert receipt.occurrence_count == 4, (
        "all four ROWIDs (incl. the Service@PayPal.example casing variant) "
        "must collapse into one sender bucket; pre-fix this reported 3"
    )
    assert receipt.cadence_label == "monthly"
    # The reported sender is the normalised lowercase form.
    assert receipt.sender == "service@paypal.example"


def test_find_recurring_charges_respects_min_regularity(envelope_db: Path) -> None:
    """Cranking regularity to 0.99 still admits the clockwork streaming sub."""
    with connect(envelope_db) as conn:
        rows = find_recurring_charges(conn, window_days=730, min_regularity=0.99)
    # The fixture spaces messages at exact 30-day intervals so regularity
    # is essentially 1.0 - even the strictest threshold must accept it.
    assert any(r.sender == "billing@streaming.example" for r in rows)


# ---------------------------------------------------------------------------
# analyze_sender - last_reply_days surface
# ---------------------------------------------------------------------------


def test_analyze_sender_exposes_last_reply_days(envelope_db: Path) -> None:
    """``analyze_sender`` now carries ``last_reply_days`` for replied senders."""
    with connect(envelope_db) as conn:
        boss = analyze_sender(conn, "boss@work.example")
        bulky = analyze_sender(conn, "noreply@bulky.example")
    assert boss is not None
    assert boss.has_replied is True
    assert boss.last_reply_days is not None
    assert boss.last_reply_days <= 7

    assert bulky is not None
    assert bulky.has_replied is False
    assert bulky.last_reply_days is None


# ---------------------------------------------------------------------------
# Small hand-made mailboxes
# ---------------------------------------------------------------------------

_DAY = 86_400


def _mail_db(tmp_path: Path, messages: list[tuple[str, str, str, float]]) -> Path:
    """Build a DB from ``(sender, subject, mailbox_url, age_days)`` rows."""
    db_path = tmp_path / "Envelope Index"
    conn = sqlite3.connect(db_path)
    conn.executescript(_E_SCHEMA)
    ids: dict[tuple[str, str], int] = {}

    def _id(table: str, column: str, value: str) -> int:
        if (table, value) not in ids:
            cur = conn.execute(f"INSERT INTO {table} ({column}) VALUES (?)", (value,))
            ids[(table, value)] = int(cur.lastrowid or 0)
        return ids[(table, value)]

    now = int(time.time())
    for sender, subject, url, age in messages:
        conn.execute(
            "INSERT INTO messages (sender, subject, mailbox, date_received) "
            "VALUES (?, ?, ?, ?)",
            (
                _id("addresses", "address", sender),
                _id("subjects", "subject", subject),
                _id("mailboxes", "url", url),
                now - int(age * _DAY),
            ),
        )
    conn.commit()
    conn.close()
    return db_path


@pytest.mark.parametrize(
    "trash",
    [
        "imap://U/Trash",
        "imap://U/Deleted%20Messages",
        "ews://U/Deleted%20Items",
        "imap://U/%5BGmail%5D/Trash",
        "imap://U/Papirkurv",
        "local:///U/Trash",
    ],
)
def test_bulk_candidates_leave_the_trash_alone(tmp_path: Path, trash: str) -> None:
    """Mail the user already deleted must not be moved back out of Trash."""
    db = _mail_db(
        tmp_path,
        [
            ("news@shop.example", "Offer", "imap://U/INBOX", 1),
            ("news@shop.example", "Offer", trash, 2),
        ],
    )
    with connect(db) as conn:
        refs = messages_for_sender_bulk(conn, "news@shop.example")
    assert [r.mailbox_name for r in refs] == ["INBOX"]


def test_auto_dispose_skips_what_a_purge_refuses(tmp_path: Path) -> None:
    """Purge and auto-dispose share one rule. They used to differ on bare
    "account" and "security", so auto-dispose moved such mail."""
    db = _mail_db(
        tmp_path,
        [
            ("bank@x.example", "Your account statement is ready", "imap://U/INBOX", 1),
            ("bank@x.example", "Important security notice", "imap://U/INBOX", 2),
            ("bank@x.example", "Summer offer", "imap://U/INBOX", 3),
        ],
    )
    with connect(db) as conn:
        refs = messages_for_sender_bulk(conn, "bank@x.example", uncategorised_only=True)
    assert [r.subject for r in refs] == ["Summer offer"]


def test_recurring_charges_ignore_twin_copies(tmp_path: Path) -> None:
    """Proton Bridge keeps each mail in INBOX and All Mail. The copy
    is not a second charge (it made every other interval 0 days)."""
    db = _mail_db(
        tmp_path,
        [
            ("bill@tv.example", "Your invoice", url, 30 * i + 1)
            for i in range(6)
            for url in ("imap://U/INBOX", "imap://U/All%20Mail")
        ],
    )
    with connect(db) as conn:
        rows = find_recurring_charges(conn)
    assert [(r.cadence_label, r.occurrence_count) for r in rows] == [("monthly", 6)]


def test_recurring_charges_find_yearly_by_default(tmp_path: Path) -> None:
    """A yearly plan needs three charges, so the default window must hold
    more than two years."""
    db = _mail_db(
        tmp_path,
        [
            ("bill@domain.example", "Your renewal invoice", "imap://U/INBOX", age)
            for age in (300, 665, 1030)
        ],
    )
    with connect(db) as conn:
        rows = find_recurring_charges(conn)
    assert [r.cadence_label for r in rows] == ["yearly"]


def test_analyze_sender_counts_multi_category_subject_once(tmp_path: Path) -> None:
    """One subject in two categories is still one non-marketing mail."""
    db = _mail_db(
        tmp_path,
        [("a@x.example", "Re: Faktura 1", "imap://U/INBOX", i) for i in range(10)]
        + [("a@x.example", "Weekly offer", "imap://U/INBOX", i) for i in range(10)],
    )
    with connect(db) as conn:
        result = analyze_sender(conn, "a@x.example")
    assert result is not None
    assert result.category_counts == {"transactional": 10, "personal": 10}
    assert (result.marketing_count, result.unclear_count) == (0, 10)


def test_sample_subject_covers_every_rowid_of_an_address(tmp_path: Path) -> None:
    """The newest mail may sit under another ``addresses`` row (casing or
    display-name variant); every ranked list must still sample it."""
    db = _mail_db(
        tmp_path,
        [
            ("Shop@x.example", "Newest invoice", "imap://U/INBOX", 1),
            ("shop@x.example", "Older invoice", "imap://U/INBOX", 5),
        ],
    )
    with connect(db) as conn:
        samples = [
            triage_table(conn, min_count=1)[0].sample_subject,
            find_buried_important(conn)[0].sample_subject,
            protect_list(conn)[0].sample_subject,
            compare_addresses_by_domain(conn, "x.example")[0].sample_subject,
        ]
    assert samples == ["Newest invoice"] * 4


# ---------------------------------------------------------------------------
# Gmail: every row sits in All Mail, the folders are rows in ``labels``
# ---------------------------------------------------------------------------

_GMAIL_LABELS_SCHEMA = """
CREATE TABLE labels (
    message_id INTEGER, mailbox_id INTEGER, PRIMARY KEY (message_id, mailbox_id)
) WITHOUT ROWID;
"""


@pytest.fixture
def gmail_db(tmp_path: Path) -> Path:
    """A Danish Gmail account next to an iCloud account.

    ``news`` has three mails in the Gmail inbox (one also marked important),
    one archived mail and one in the iCloud inbox. The user has answered
    ``friend``.
    """
    all_mail = "imap://G/%5BGmail%5D/Alle%20mails"
    db = _mail_db(
        tmp_path,
        [
            ("news@shop.example", "Invoice 1", all_mail, 1),
            ("news@shop.example", "Invoice 2", all_mail, 31),
            ("news@shop.example", "Invoice 3", all_mail, 61),
            ("news@shop.example", "Archived offer", all_mail, 0),
            ("news@shop.example", "Invoice 4", "imap://I/INBOX", 91),
            ("friend@home.example", "Hello", all_mail, 3),
            ("me@g.example", "Re: Hello", all_mail, 2),
        ],
    )
    conn = sqlite3.connect(db)
    conn.executescript(_GMAIL_LABELS_SCHEMA)
    conn.execute(
        "INSERT INTO mailboxes (ROWID, url) VALUES (10, 'imap://G/INBOX'), "
        "(11, 'imap://G/%5BGmail%5D/Sendte%20mails'), "
        "(12, 'imap://G/%5BGmail%5D/Vigtigt')"
    )
    conn.executemany(
        "INSERT INTO labels (message_id, mailbox_id) VALUES (?, ?)",
        [(1, 10), (1, 12), (2, 10), (3, 10), (6, 10), (7, 11)],
    )
    conn.execute(
        "INSERT INTO recipients (message, address, type) "
        "SELECT 7, ROWID, 1 FROM addresses WHERE address = 'friend@home.example'"
    )
    conn.commit()
    conn.close()
    return db


def test_inbox_scope_includes_gmail(gmail_db: Path) -> None:
    """INBOX means both inboxes, each mail once, and no archived mail."""
    with connect(gmail_db) as conn:
        triage = {r.sender: r.count_total for r in triage_table(conn, min_count=1)}
        buried = {
            r.sender: r.count_total
            for r in find_buried_important(conn, max_count_per_sender=5)
        }
        protect = {r.sender: r.count_total for r in protect_list(conn)}
        domain = compare_addresses_by_domain(conn, "shop.example")
        analysis = analyze_sender(conn, "news@shop.example", mailbox="INBOX")
        samples = sample_messages_for_sender(
            conn, "news@shop.example", n=10, mailbox="INBOX"
        )
        bulk = messages_for_sender_bulk(conn, "news@shop.example", mailbox="INBOX")
        charges = find_recurring_charges(conn, mailbox="INBOX")

    assert triage == {"news@shop.example": 4, "friend@home.example": 1}
    assert buried == {"news@shop.example": 3}  # 90-day window
    assert protect == {"news@shop.example": 4, "friend@home.example": 1}
    assert [(r.count_total, r.sample_subject) for r in domain] == [(4, "Invoice 1")]
    assert analysis is not None and analysis.count_total == 4
    assert [s.subject for s in samples] == [f"Invoice {i}" for i in (1, 2, 3, 4)]
    assert [r.subject for r in bulk] == [f"Invoice {i}" for i in (1, 2, 3, 4)]
    assert [r.occurrence_count for r in charges] == [4]


def test_mailbox_scope_works_for_other_gmail_labels(gmail_db: Path) -> None:
    with connect(gmail_db) as conn:
        rows = triage_table(conn, mailbox="[Gmail]/Vigtigt", min_count=1)
    assert [(r.sender, r.count_total) for r in rows] == [("news@shop.example", 1)]


def test_replies_sent_from_gmail_protect_the_sender(gmail_db: Path) -> None:
    with connect(gmail_db) as conn:
        analysis = analyze_sender(conn, "friend@home.example")
        protect = {r.sender: r for r in protect_list(conn)}
        domain = compare_addresses_by_domain(conn, "home.example")
    assert analysis is not None
    assert (analysis.reply_count, analysis.last_reply_days) == (1, 2)
    assert protect["friend@home.example"].reasons == ["replied_recent"]
    assert [r.reply_count for r in domain] == [1]


def test_analyze_sender_splits_newsletters_from_unclear_mail(
    envelope_db: Path,
) -> None:
    """No receipt word is not enough to be a newsletter: Mail must also have
    seen an unsubscribe link. ``NULL`` means it has not."""
    conn = sqlite3.connect(envelope_db)
    conn.execute(
        "UPDATE messages SET unsubscribe_type = CASE WHEN ROWID % 2 THEN 0 END "
        "WHERE ROWID IN (SELECT m.ROWID FROM messages m JOIN addresses a "
        "ON a.ROWID = m.sender WHERE a.address = 'noreply@bulky.example' LIMIT 8)"
    )
    conn.commit()
    conn.close()
    with connect(envelope_db) as ro:
        result = analyze_sender(ro, "noreply@bulky.example")
    assert result is not None
    assert (result.marketing_count, result.unclear_count) == (42, 8)
