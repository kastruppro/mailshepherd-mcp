"""SQL queries against the Apple Mail Envelope Index.

These are the read primitives the MCP tool layer wraps. All queries are
parameterised - never interpolate user input into SQL strings.

Accounts are derived from the UUID prefix of ``mailboxes.url`` because
the Envelope Index has no explicit ``accounts`` table. Mailbox URLs
look like ``imap://1A2B3C4D-0000-4000-8000-000000000001/INBOX`` or
``local:///path/SendLater``.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from urllib.parse import quote

from ..classify.patterns import (
    CATEGORIES,
    RECURRING_CHARGE_PATTERN,
    CategoryKey,
    is_protected_subject,
)
from ..mailbox_url import parse_mailbox_url
from .envelope import has_labels, has_message_id_header

# Recency threshold (days) used to split the ``replied`` protect-list
# reason into ``replied_recent`` vs ``replied_historical``. The LLM uses
# this to differentiate active personal/business relationships from
# stale historical ones (you bought once from a shop years ago).
REPLIED_RECENT_DAYS = 90


# Shared CTE prefix used by every grouped query. Apple Mail's
# ``addresses`` table has no UNIQUE constraint on ``address`` - only a
# ``COLLATE NOCASE`` declaration. The same email can therefore live
# under several ROWIDs, typically because Mail.app stores a display-
# name variant ("Foo <bar@x.com>" vs "bar@x.com") as a fresh row. If we
# grouped per ``a.ROWID`` we would split one logical sender into 2-3
# rows (the user noticed ``service@paypal.dk`` appearing twice in
# ``protect_list``). Normalising on ``lower(address)`` collapses all
# variants into one bucket. Every query that aggregates by sender
# JOINs through this CTE.
# The CTE *definition* (no ``WITH`` keyword) so it can either stand
# alone or be the first of several CTEs in a ``WITH ..., other AS (...)``
# chain.
_ADDR_NORM_DEF = (
    "addr_norm AS (SELECT ROWID AS rowid, lower(address) AS addr FROM addresses)"
)


def _latest_subject_def(mb_clause: str) -> str:
    """CTE ``latest``: the newest subject per sender inside the mailbox scope.

    One grouped scan; SQLite takes ``subject`` from the row that holds the
    ``MAX``. A subquery per sender walked every message once per result row
    and took seconds on a 40K mailbox. Needs ``addr_norm`` before it and
    binds the parameters of ``mb_clause`` once.
    """
    return f"""latest AS (
            SELECT
                an.addr AS addr,
                s.subject AS subject,
                MAX(m.date_received) AS ts
            FROM messages m
            JOIN addr_norm an ON an.rowid = m.sender
            JOIN subjects s ON s.ROWID = m.subject
            JOIN mailboxes mb ON mb.ROWID = m.mailbox
            WHERE m.deleted = 0
              {mb_clause}
            GROUP BY an.addr
        )"""


# ---------------------------------------------------------------------------
# Account / mailbox primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    """A logical account, inferred from mailbox URL prefixes."""

    account_id: str
    """Stable identifier: scheme + UUID (e.g. ``imap:1A2B3C4D-...``)."""

    scheme: str
    """``imap``, ``pop``, ``local``, ``ews``, …"""

    uuid: str
    """The account UUID portion of the URL."""

    mailbox_count: int
    """Number of distinct mailboxes under this account."""

    total_messages: int
    """Sum of ``mailboxes.total_count`` for this account."""

    unread_messages: int
    """Sum of ``mailboxes.unread_count`` for this account."""


@dataclass(frozen=True)
class Mailbox:
    """A single mailbox / folder."""

    rowid: int
    account_id: str
    name: str
    """Human-readable mailbox name (last URL segment, percent-decoded)."""
    url: str
    """Full mailbox URL as stored in the DB."""
    total_count: int
    unread_count: int


def _split_url(url: str) -> tuple[str, str, str]:
    """Return (scheme, uuid_or_host, name) from a mailbox URL - DISPLAY form.

    Thin wrapper over :func:`mailshepherd_mcp.mailbox_url.parse_mailbox_url`
    that substitutes human-facing placeholders (``"(none)"`` for a
    missing account, ``"(root)"`` for the account root) used by
    ``list_accounts`` / ``list_mailboxes``.

    **Do NOT use this for ``MessageRef.mailbox_account_uuid``** - the
    ``"(none)"`` placeholder is truthy and would break the empty-string
    "top-level / On My Mac" convention that
    ``bulk_action``/``undo``/``sweep`` rely on. Call
    :func:`parse_mailbox_url` directly for that.
    """
    scheme, netloc, name = parse_mailbox_url(url)
    return scheme, netloc or "(none)", name or "(root)"


def list_accounts(conn: sqlite3.Connection) -> list[Account]:
    """Aggregate accounts from the mailbox URL UUID prefixes.

    Returns one row per unique ``(scheme, uuid)`` pair with mailbox and
    message totals so the LLM can see at a glance how big each account
    is.
    """
    rows = conn.execute(
        "SELECT url, total_count, unread_count FROM mailboxes"
    ).fetchall()

    buckets: dict[tuple[str, str], dict] = {}
    for row in rows:
        scheme, uuid, _ = _split_url(row["url"])
        key = (scheme, uuid)
        b = buckets.setdefault(
            key,
            {"mailbox_count": 0, "total": 0, "unread": 0},
        )
        b["mailbox_count"] += 1
        b["total"] += row["total_count"] or 0
        b["unread"] += row["unread_count"] or 0

    return [
        Account(
            account_id=f"{scheme}:{uuid}",
            scheme=scheme,
            uuid=uuid,
            mailbox_count=b["mailbox_count"],
            total_messages=b["total"],
            unread_messages=b["unread"],
        )
        for (scheme, uuid), b in sorted(
            buckets.items(), key=lambda kv: -kv[1]["unread"]
        )
    ]


def list_mailboxes(
    conn: sqlite3.Connection,
    account_id: str | None = None,
) -> list[Mailbox]:
    """List mailboxes, optionally filtered to a single account.

    Args:
        account_id: ``scheme:uuid`` as returned by ``list_accounts``.
            ``None`` returns every mailbox.
    """
    sql = (
        "SELECT ROWID, url, total_count, unread_count "
        "FROM mailboxes ORDER BY total_count DESC"
    )
    rows = conn.execute(sql).fetchall()

    out: list[Mailbox] = []
    for row in rows:
        scheme, uuid, name = _split_url(row["url"])
        acct = f"{scheme}:{uuid}"
        if account_id and acct != account_id:
            continue
        out.append(
            Mailbox(
                rowid=row["ROWID"],
                account_id=acct,
                name=name,
                url=row["url"],
                total_count=row["total_count"] or 0,
                unread_count=row["unread_count"] or 0,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Triage primitives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SenderRow:
    """One row of ``triage_table`` - fits in ~120 LLM tokens."""

    sender: str
    """Email address (lowercased by SQLite's NOCASE collation)."""

    domain: str
    """Domain portion of ``sender``."""

    count_total: int
    count_unread: int
    count_30d: int

    first_seen: str
    """ISO date, UTC."""
    last_seen: str

    sample_subject: str
    """Most recent subject line, truncated to 80 chars."""

    has_unsubscribe: bool
    """True if Apple Mail tagged any message from this sender with a
    non-zero ``unsubscribe_type`` (i.e. it parsed a List-Unsubscribe
    header)."""

    automated_ratio: float
    """Fraction of messages Apple marked as ``automated_conversation``.
    Range [0.0, 1.0]."""

    unsub_likelihood: float
    """Cheap proxy in [0.0, 1.0] for "this sender is bulk and probably
    has an unsubscribe URL." Computed server-side from Apple's signals
    plus our own heuristics so the LLM doesn't have to."""


def _in_mailbox_sql(
    conn: sqlite3.Connection,
    message: str,
    mailbox: str,
    url_test: Callable[[str], str],
) -> str:
    """SQL for "this message is in a mailbox whose URL passes ``url_test``".

    A message counts when its own mailbox passes, or when it has a label that
    does. Gmail needs the second part: see :func:`envelope.has_labels`.

    ``message`` and ``mailbox`` are the table aliases in the caller's query.
    ``url_test`` gets a column name and returns the condition for it. Its
    parameters must be bound once per use in the result.
    """
    own = url_test(f"{mailbox}.url")
    if not has_labels(conn):
        return own
    # IN, not a join: a message with two matching labels must count once.
    return (
        f"({own} OR {message}.ROWID IN ("
        "SELECT l.message_id FROM labels l "
        "JOIN mailboxes lb ON lb.ROWID = l.mailbox_id "
        f"WHERE {url_test('lb.url')}))"
    )


def _mailbox_filter(
    conn: sqlite3.Connection, mailbox: str | None
) -> tuple[str, list[str]]:
    """Return a (where-clause-fragment, params) for mailbox filtering.

    ``mailbox`` is matched against the trailing path segment of
    ``mailboxes.url`` using a LIKE so callers can say ``"INBOX"`` and
    match ``imap://UUID/INBOX``. Pass ``None`` to span every mailbox.

    The caller passes a *percent-decoded* mailbox name (the same shape
    ``list_mailboxes`` returns, e.g. ``"All Mail"``), but ``mailboxes.url``
    stores it percent-encoded (``All%20Mail``). We therefore re-encode
    the name with :func:`urllib.parse.quote` before building the LIKE
    pattern - otherwise any mailbox whose name contains a space or
    non-ASCII character (``"All Mail"``, Danish ``"Sendt post"``) would
    silently match nothing and the tool would return empty results with
    no error. LIKE metacharacters in the encoded name are escaped via an
    explicit ``ESCAPE`` clause so ``%`` / ``_`` are matched literally.
    """
    if not mailbox:
        return ("", [])
    # ``safe="/"`` keeps nested-mailbox separators (Work/Projects) intact
    # - Mail stores those as literal slashes between encoded segments.
    encoded = quote(mailbox, safe="/")
    like = encoded.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    clause = _in_mailbox_sql(conn, "m", "mb", lambda url: rf"{url} LIKE ? ESCAPE '\'")
    return f"AND {clause}", [f"%/{like}"] * clause.count("?")


# Sent-mailbox URL shapes across providers. ``mailboxes.url`` is
# percent-encoded, so the literal account "Sent" folder is ``.../Sent``
# but iCloud uses ``.../Sent%20Messages``, Gmail ``.../Sent%20Mail``
# (under ``[Gmail]``, in Danish ``.../Sendte%20mails``), Exchange
# ``.../Sent%20Items`` and Danish locales ``.../Sendt`` etc. Matching only
# ``%/Sent`` (the old behaviour) zeroed ``reply_count`` for every
# iCloud/Gmail/Exchange account, silently disabling the replied-protect
# signal and letting a real correspondent be routed into
# ``unsubscribe_and_purge``. We over-match within the Sent family on
# purpose - a false positive merely protects a sender, never purges one.
_SENT_MAILBOX_URL_PATTERNS: tuple[str, ...] = (
    "%/Sent",
    "%/Sent%20Mail",
    "%/Sent%20Messages",
    "%/Sent%20Items",
    "%/Sendt",
    "%/Sendt%20post",
    "%/Sendte%20elementer",
    "%/Sendte%20mails",
)


# Trash shapes, same idea. Mail the user already deleted must never be a
# bulk candidate: moving it would take it OUT of Trash, and Mail's own
# "erase deleted messages" timer would start over.
_TRASH_MAILBOX_URL_PATTERNS: tuple[str, ...] = (
    "%/Trash",
    "%/Bin",
    "%/Deleted%20Messages",
    "%/Deleted%20Items",
    "%/Papirkurv",
    "%/Slettet%20post",
    "%/Slettede%20elementer",
)


def _url_matches_any(column: str, patterns: tuple[str, ...]) -> str:
    """Return a parenthesised ``OR`` of ``<column> LIKE '<pattern>'``.

    Patterns are fixed module constants (no user input, no quote chars),
    so embedding them as SQL string literals is injection-safe and keeps
    the surrounding queries' positional-parameter ordering unchanged.
    """
    return "(" + " OR ".join(f"{column} LIKE '{p}'" for p in patterns) + ")"


def _is_sent_sql(conn: sqlite3.Connection) -> str:
    """SQL for "the user sent this". Needs aliases ``m_sent`` and ``mb_sent``."""
    return _in_mailbox_sql(
        conn,
        "m_sent",
        "mb_sent",
        lambda url: _url_matches_any(url, _SENT_MAILBOX_URL_PATTERNS),
    )


def triage_table(
    conn: sqlite3.Connection,
    *,
    mailbox: str | None = "INBOX",
    min_count: int = 3,
    limit: int = 200,
    window_days: int = 30,
    unread_only: bool = False,
) -> list[SenderRow]:
    """Group inbox by sender and return a ranked list for cleanup.

    One SQL pass. The result is intentionally small (~200 rows × ~120
    tokens) so the LLM can survey the entire mailbox cheaply.

    Args:
        mailbox: Mailbox name to scope to (e.g. ``"INBOX"``). Defaults
            to ``"INBOX"``. Pass ``None`` to span every mailbox.
        min_count: Drop senders with fewer than this many messages.
            Defaults to 3 - sub-3 noise is irrelevant for bulk cleanup
            and would balloon the result set.
        limit: Maximum rows returned. Defaults to 200 (in practice
            covers >90% of a typical 40K inbox).
        window_days: Look-back window for ``count_30d``.
        unread_only: If True, only count unread messages.

    Returns:
        List of ``SenderRow`` ordered by ``count_unread DESC, count_total DESC``.
        Empty list if nothing matched.
    """
    mb_clause, mb_params = _mailbox_filter(conn, mailbox)
    unread_clause = "AND m.read = 0" if unread_only else ""

    # Apple Mail stores the same email under multiple ROWIDs when the
    # display-name part varies, so we normalise on ``lower(address)``
    # everywhere instead of grouping per-ROWID. See ``_ADDR_NORM_DEF``.
    sql = f"""
        WITH {_ADDR_NORM_DEF},
        {_latest_subject_def(mb_clause)}
        SELECT
            an.addr AS sender,
            COUNT(*) AS count_total,
            SUM(CASE WHEN m.read = 0 THEN 1 ELSE 0 END) AS count_unread,
            SUM(CASE WHEN m.date_received > strftime('%s','now',?)
                     THEN 1 ELSE 0 END) AS count_30d,
            MIN(m.date_received) AS first_seen_ts,
            MAX(m.date_received) AS last_seen_ts,
            MAX(CASE WHEN m.unsubscribe_type > 0 THEN 1 ELSE 0 END)
                AS has_unsubscribe,
            AVG(CASE WHEN m.automated_conversation = 1
                     THEN 1.0 ELSE 0.0 END) AS automated_ratio,
            substr(latest.subject, 1, 80) AS sample_subject
        FROM messages m
        JOIN addr_norm an ON an.rowid = m.sender
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        LEFT JOIN latest ON latest.addr = an.addr
        WHERE m.deleted = 0
          {unread_clause}
          {mb_clause}
        GROUP BY an.addr
        HAVING count_total >= ?
        ORDER BY count_unread DESC, count_total DESC
        LIMIT ?
    """
    params = [
        *mb_params,  # ``latest`` CTE
        f"-{int(window_days)} days",
        *mb_params,  # outer WHERE
        int(min_count),
        int(limit),
    ]
    rows = conn.execute(sql, params).fetchall()
    return [_row_to_sender(r) for r in rows]


def _row_to_sender(row: sqlite3.Row) -> SenderRow:
    """Map a result row to a ``SenderRow`` and compute ``unsub_likelihood``."""
    address: str = row["sender"] or ""
    domain = _domain_of(address)
    local = address.split("@", 1)[0].lower() if "@" in address else ""

    automated_ratio = float(row["automated_ratio"] or 0.0)
    has_unsub = bool(row["has_unsubscribe"])

    # Cheap likelihood proxy. Apple's own signals dominate; pattern
    # matches are tie-breakers. Stays in [0, 1].
    score = 0.0
    if has_unsub:
        score += 0.55
    score += 0.25 * automated_ratio
    if local in {
        "noreply",
        "no-reply",
        "no_reply",
        "donotreply",
        "do-not-reply",
        "newsletter",
        "news",
        "info",
        "hello",
        "updates",
        "notifications",
        "mailer-daemon",
        "postmaster",
    } or local.startswith(("noreply", "no-reply", "news", "newsletter")):
        score += 0.10
    if any(
        domain.endswith(suffix)
        for suffix in (
            "substack.com",
            "beehiiv.com",
            "mailchimp.com",
            "mcsv.net",
            "sendgrid.net",
            "convertkit-mail.com",
            "convertkit-mail2.com",
            "buttondown.email",
            "ghost.io",
            "mailgun.org",
            "klaviyo.com",
            "hubspot.com",
            "campaign-archive.com",
        )
    ):
        score += 0.10

    return SenderRow(
        sender=address,
        domain=domain,
        count_total=int(row["count_total"]),
        count_unread=int(row["count_unread"] or 0),
        count_30d=int(row["count_30d"] or 0),
        first_seen=_iso_utc(row["first_seen_ts"]),
        last_seen=_iso_utc(row["last_seen_ts"]),
        sample_subject=(row["sample_subject"] or "").strip(),
        has_unsubscribe=has_unsub,
        automated_ratio=round(automated_ratio, 3),
        unsub_likelihood=round(min(score, 1.0), 3),
    )


# ---------------------------------------------------------------------------
# Buried-important primitive
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImportantRow:
    """One row of ``find_buried_important`` - protect-list candidate."""

    sender: str
    domain: str
    count_total: int
    last_seen: str
    sample_subject: str


def find_buried_important(
    conn: sqlite3.Connection,
    *,
    mailbox: str | None = "INBOX",
    window_days: int = 90,
    max_count_per_sender: int = 2,
    limit: int = 100,
) -> list[ImportantRow]:
    """Find low-volume senders with transactional-looking subjects.

    The inverse of ``triage_table``: pick senders who appear rarely and
    whose latest subject is protected (invoices, receipts, password
    resets, contracts; see ``is_protected_subject``). The LLM uses this
    list to *protect* mail before any bulk action.

    Args:
        mailbox: Mailbox scope (default INBOX).
        window_days: How far back to look. Defaults to 90 days.
        max_count_per_sender: Drop senders who appear more often than
            this in the window - they're bulk by definition.
        limit: Result cap.
    """
    mb_clause, mb_params = _mailbox_filter(conn, mailbox)

    # Few rows survive the count and recency filter, so the subject rule
    # runs in Python on those.
    sql = f"""
        WITH {_ADDR_NORM_DEF},
        {_latest_subject_def(mb_clause)}
        SELECT
            an.addr AS sender,
            COUNT(*) AS count_total,
            MAX(m.date_received) AS last_seen_ts,
            substr(latest.subject, 1, 120) AS sample_subject
        FROM messages m
        JOIN addr_norm an ON an.rowid = m.sender
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        LEFT JOIN latest ON latest.addr = an.addr
        WHERE m.deleted = 0
          AND m.date_received > strftime('%s','now',?)
          {mb_clause}
        GROUP BY an.addr
        HAVING count_total <= ?
        ORDER BY last_seen_ts DESC
    """
    params = [
        *mb_params,  # ``latest`` CTE
        f"-{int(window_days)} days",
        *mb_params,  # outer WHERE
        int(max_count_per_sender),
    ]
    rows = conn.execute(sql, params).fetchall()

    out: list[ImportantRow] = []
    for r in rows:
        subj = (r["sample_subject"] or "").strip()
        if not is_protected_subject(subj):
            continue
        address = r["sender"] or ""
        domain = _domain_of(address)
        out.append(
            ImportantRow(
                sender=address,
                domain=domain,
                count_total=int(r["count_total"]),
                last_seen=_iso_utc(r["last_seen_ts"]),
                sample_subject=subj,
            )
        )
        if len(out) >= limit:
            break
    return out


# "This subject matches at least one category". Binds every pattern in
# ``CATEGORIES`` once, in order.
_ANY_CATEGORY_SQL = " OR ".join("s.subject REGEXP ?" for _ in CATEGORIES)


# ---------------------------------------------------------------------------
# analyze_sender + protect_list - the "what's important here?" layer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SenderAnalysis:
    """Deep breakdown of a single sender. Returned by ``analyze_sender``.

    Token cost: ~250 tokens regardless of the underlying message count
    (samples are capped). Designed so the LLM can decide on ONE policy
    per sender from one tool call.
    """

    sender: str
    domain: str
    count_total: int
    count_unread: int
    count_flagged: int
    """Messages the user has manually flagged in Mail.app."""
    reply_count: int
    """Number of times the user has sent a message *to* this sender
    (counted across every Sent mailbox, and Gmail's Sent label)."""
    has_replied: bool
    """``True`` if ``reply_count > 0`` - strong protect signal."""
    last_reply_days: int | None
    """Days since the user last replied, or ``None`` if never replied.
    Lets the LLM distinguish an active relationship (≤90 days) from a
    stale historical one (purchased once years ago)."""
    first_seen: str
    last_seen: str
    category_counts: dict[CategoryKey, int] = field(default_factory=dict)
    """Per-category subject match counts (transactional / personal /
    account / official). Sums may overlap because a single subject can
    fall into several categories."""
    category_samples: dict[CategoryKey, list[str]] = field(default_factory=dict)
    """Up to ``sample_n`` recent example subjects per matched category."""
    marketing_count: int = 0
    """Clear newsletters: the subject matched *none* of the categories, and
    Mail saw an unsubscribe link."""
    unclear_count: int = 0
    """The subject matched no category, but there is no unsubscribe link
    either. Can be a receipt in words we don't know, so ``bulk_action``
    leaves these alone."""
    automated_ratio: float = 0.0
    """Fraction Apple Mail marked as ``automated_conversation = 1``."""
    has_apple_unsubscribe: bool = False
    """Any message from this sender that Apple Mail tagged with
    ``unsubscribe_type > 0``."""


def analyze_sender(
    conn: sqlite3.Connection,
    sender_address: str,
    *,
    sample_n: int = 3,
    mailbox: str | None = None,
) -> SenderAnalysis | None:
    """Produce a full per-sender breakdown.

    Run this on demand for any sender that came out of ``triage_table``
    or ``protect_list`` and you need to decide a policy for. One call
    returns counts, reply-history, samples per category, and the basic
    Apple-Mail-side signals - enough for an LLM to pick
    ``protect`` / ``unsubscribe_and_purge`` /
    ``keep_subscribed_auto_dispose`` / ``active`` from a single
    paragraph of context.

    Args:
        sender_address: Exact email (case-insensitive - matched against
            ``addresses.address`` which has NOCASE collation).
        sample_n: Sample subjects per category, capped (default 3).
        mailbox: Optional mailbox scope. ``None`` spans every mailbox
            so you can decide on the basis of the sender's full
            history.

    Returns:
        ``SenderAnalysis`` or ``None`` if the address is unknown.
    """
    # Apple Mail's addresses table has no UNIQUE constraint - the same
    # email can have several ROWIDs. Pull every ROWID that matches the
    # lowercased address so the aggregates below include all of them.
    addr_rows = conn.execute(
        "SELECT ROWID FROM addresses WHERE lower(address) = ?",
        (sender_address.lower(),),
    ).fetchall()
    if not addr_rows:
        return None
    addr_ids = [int(r["ROWID"]) for r in addr_rows]
    placeholders = ",".join("?" * len(addr_ids))

    mb_clause, mb_params = _mailbox_filter(conn, mailbox)

    # 1. Aggregate counts in a single pass. Subject categorisation runs
    #    via the registered REGEXP function.
    cat_select = ", ".join(
        f"SUM(CASE WHEN s.subject REGEXP ? THEN 1 ELSE 0 END) AS cat_{k}"
        for k in CATEGORIES
    )
    sql = f"""
        SELECT
            COUNT(*) AS count_total,
            SUM(CASE WHEN m.read = 0 THEN 1 ELSE 0 END) AS count_unread,
            SUM(CASE WHEN m.flagged = 1 THEN 1 ELSE 0 END) AS count_flagged,
            SUM(CASE WHEN m.unsubscribe_type > 0 THEN 1 ELSE 0 END) AS has_unsub,
            AVG(CASE WHEN m.automated_conversation = 1 THEN 1.0 ELSE 0.0 END)
                AS automated_ratio,
            MIN(m.date_received) AS first_ts,
            MAX(m.date_received) AS last_ts,
            {cat_select},
            SUM(CASE WHEN NOT ({_ANY_CATEGORY_SQL}) THEN 1 ELSE 0 END)
                AS uncategorised,
            SUM(CASE WHEN m.unsubscribe_type > 0 AND NOT ({_ANY_CATEGORY_SQL})
                THEN 1 ELSE 0 END) AS marketing
        FROM messages m
        JOIN subjects s ON s.ROWID = m.subject
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        WHERE m.deleted = 0
          AND m.sender IN ({placeholders})
          {mb_clause}
    """
    patterns = [pat.pattern for pat in CATEGORIES.values()]
    # cat_select, then uncategorised, then marketing
    params: list[object] = [*patterns, *patterns, *patterns]
    params.extend(addr_ids)
    params.extend(mb_params)
    row = conn.execute(sql, params).fetchone()
    if not row or not row["count_total"]:
        return SenderAnalysis(
            sender=sender_address.lower(),
            domain=_domain_of(sender_address),
            count_total=0,
            count_unread=0,
            count_flagged=0,
            reply_count=0,
            has_replied=False,
            last_reply_days=None,
            first_seen="",
            last_seen="",
        )

    cat_counts: dict[CategoryKey, int] = {
        k: int(row[f"cat_{k}"] or 0) for k in CATEGORIES
    }

    # 2. Sample subjects per non-empty category.
    samples: dict[CategoryKey, list[str]] = {}
    for cat, pat in CATEGORIES.items():
        if cat_counts[cat] == 0:
            continue
        rows = conn.execute(
            f"""
            SELECT DISTINCT substr(s.subject, 1, 100) AS subject
            FROM messages m
            JOIN subjects s ON s.ROWID = m.subject
            JOIN mailboxes mb ON mb.ROWID = m.mailbox
            WHERE m.deleted = 0
              AND m.sender IN ({placeholders})
              AND s.subject REGEXP ?
              {mb_clause}
            ORDER BY m.date_received DESC
            LIMIT ?
            """,
            [*addr_ids, pat.pattern, *mb_params, int(sample_n)],
        ).fetchall()
        samples[cat] = [r["subject"].strip() for r in rows if r["subject"]]

    # 3. Reply count + most-recent reply timestamp. Messages in any Sent
    #    mailbox whose recipients include this address. Independent of
    #    the mailbox scope above so even "INBOX-only" callers see
    #    whether the relationship is bidirectional, and how fresh it
    #    is. ``r.address`` may be ANY ROWID for this email - so we
    #    match against the full ROWID set.
    reply_row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS reply_count,
            MAX(m_sent.date_received) AS last_reply_ts
        FROM messages m_sent
        JOIN recipients r ON r.message = m_sent.ROWID
        JOIN mailboxes mb_sent ON mb_sent.ROWID = m_sent.mailbox
        WHERE r.address IN ({placeholders})
          AND {_is_sent_sql(conn)}
          AND m_sent.deleted = 0
        """,
        addr_ids,
    ).fetchone()
    reply_count = int(reply_row["reply_count"] or 0)
    last_reply_days = (
        _days_since(reply_row["last_reply_ts"]) if reply_count > 0 else None
    )

    return SenderAnalysis(
        sender=sender_address,
        domain=_domain_of(sender_address),
        count_total=int(row["count_total"]),
        count_unread=int(row["count_unread"] or 0),
        count_flagged=int(row["count_flagged"] or 0),
        reply_count=reply_count,
        has_replied=reply_count > 0,
        last_reply_days=last_reply_days,
        first_seen=_iso_utc(row["first_ts"]),
        last_seen=_iso_utc(row["last_ts"]),
        category_counts={k: v for k, v in cat_counts.items() if v > 0},
        category_samples=samples,
        marketing_count=int(row["marketing"] or 0),
        unclear_count=int(row["uncategorised"] or 0) - int(row["marketing"] or 0),
        automated_ratio=round(float(row["automated_ratio"] or 0.0), 3),
        has_apple_unsubscribe=bool(row["has_unsub"]),
    )


@dataclass(frozen=True)
class ProtectCandidate:
    """One entry in the protect list.

    Each candidate carries the *reasons* it qualified so the LLM can
    show the user why a sender ended up here. Multiple reasons usually
    co-occur (e.g. a sender you've replied to who also has occasional
    invoice subjects).
    """

    sender: str
    domain: str
    count_total: int
    count_unread: int
    reply_count: int
    flagged_count: int
    last_reply_days: int | None
    """Days since the user last replied (``None`` if never replied).
    Drives the ``replied_recent`` vs ``replied_historical`` reason
    split - see ``REPLIED_RECENT_DAYS``."""
    last_seen: str
    sample_subject: str
    reasons: list[str]
    """One or more of: ``replied_recent`` (last reply ≤90 days ago),
    ``replied_historical`` (last reply >90 days ago - stale
    relationship), ``flagged``, ``low_volume_transactional`` (the
    classic find_buried_important case), ``has_transactional``
    (club-mail case - sender is bulk but has at least one transactional
    subject), ``has_account``, ``has_official``."""


def protect_list(
    conn: sqlite3.Connection,
    *,
    mailbox: str | None = "INBOX",
    window_days: int = 365,
    low_volume_threshold: int = 5,
    limit: int = 300,
) -> list[ProtectCandidate]:
    """Comprehensive protect candidates - covers four signals at once.

    Combines the four protect signals into one ranked list:

    1. **Low-volume transactional** - sender with ≤ ``low_volume_threshold``
       messages in the window AND a transactional subject. Catches the
       single-shot invoice / receipt / password-reset case.
    2. **Has any transactional / account / official subject** - any
       volume. Catches the *club-mail* case where Elgiganten sends 1000
       marketing emails but also occasional order confirmations.
    3. **User has replied** - sender appears as recipient in the Sent
       mailbox. Strong protect signal regardless of subject.
    4. **User has flagged a message** - explicit "I care about this"
       signal.

    Args:
        mailbox: Mailbox scope for the inbound mail analysis. Defaults
            to ``"INBOX"``. Reply counting always spans every Sent
            mailbox.
        window_days: How far back to look at inbound mail. Default 365.
        low_volume_threshold: Senders at-or-below this count get the
            ``low_volume_transactional`` reason (matches the original
            ``find_buried_important`` semantics).
        limit: Result cap.

    Returns:
        Ranked list, strongest signal first. Each row ~150 tokens.
    """
    mb_clause, mb_params = _mailbox_filter(conn, mailbox)

    # Single SQL pass: subject categorisation via REGEXP, reply counts
    # via LATERAL-style subquery, all aggregated per sender. Returns
    # ONLY senders with at least one protect signal - the HAVING clause
    # below filters noise.
    pattern_params = [pat.pattern for pat in CATEGORIES.values()]
    cat_select = ", ".join(
        f"SUM(CASE WHEN s.subject REGEXP ? THEN 1 ELSE 0 END) AS cat_{k}"
        for k in CATEGORIES
    )
    sql = f"""
        WITH {_ADDR_NORM_DEF},
        {_latest_subject_def(mb_clause)},
        reply_counts AS (
            SELECT
                an_r.addr AS addr_key,
                COUNT(*) AS reply_count,
                MAX(m_sent.date_received) AS last_reply_ts
            FROM messages m_sent
            JOIN recipients r ON r.message = m_sent.ROWID
            JOIN addr_norm an_r ON an_r.rowid = r.address
            JOIN mailboxes mb_sent ON mb_sent.ROWID = m_sent.mailbox
            WHERE {_is_sent_sql(conn)}
              AND m_sent.deleted = 0
            GROUP BY an_r.addr
        )
        SELECT
            an.addr AS sender,
            COUNT(*) AS count_total,
            SUM(CASE WHEN m.read = 0 THEN 1 ELSE 0 END) AS count_unread,
            SUM(CASE WHEN m.flagged = 1 THEN 1 ELSE 0 END) AS count_flagged,
            COALESCE(rc.reply_count, 0) AS reply_count,
            rc.last_reply_ts AS last_reply_ts,
            MAX(m.date_received) AS last_ts,
            substr(latest.subject, 1, 100) AS sample_subject,
            {cat_select}
        FROM messages m
        JOIN addr_norm an ON an.rowid = m.sender
        JOIN subjects s ON s.ROWID = m.subject
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        LEFT JOIN reply_counts rc ON rc.addr_key = an.addr
        LEFT JOIN latest ON latest.addr = an.addr
        WHERE m.deleted = 0
          AND m.date_received > strftime('%s','now',?)
          {mb_clause}
        GROUP BY an.addr
        -- Not ``personal``: spam uses reply prefixes too, and reply_count
        -- is the reliable signal.
        HAVING cat_transactional > 0
            OR cat_account > 0
            OR cat_official > 0
            OR count_flagged > 0
            OR reply_count > 0
        ORDER BY
            (count_flagged * 100
             + (CASE WHEN reply_count > 0 THEN 50 ELSE 0 END)
             + cat_transactional
             + cat_official
             + cat_account) DESC,
            last_ts DESC
        LIMIT ?
    """

    params: list[object] = [
        *mb_params,  # ``latest`` CTE
        *pattern_params,  # 4 patterns for the cat_select SUMs
        f"-{int(window_days)} days",  # date window
        *mb_params,  # mailbox filter
        int(limit),
    ]

    rows = conn.execute(sql, params).fetchall()
    out: list[ProtectCandidate] = []
    for r in rows:
        reasons: list[str] = []
        if int(r["count_flagged"] or 0) > 0:
            reasons.append("flagged")
        reply_count = int(r["reply_count"] or 0)
        last_reply_days = _days_since(r["last_reply_ts"]) if reply_count > 0 else None
        if reply_count > 0:
            if last_reply_days is not None and last_reply_days <= REPLIED_RECENT_DAYS:
                reasons.append("replied_recent")
            else:
                reasons.append("replied_historical")
        tx = int(r["cat_transactional"] or 0)
        if tx > 0:
            if int(r["count_total"]) <= low_volume_threshold:
                reasons.append("low_volume_transactional")
            else:
                reasons.append("has_transactional")
        if int(r["cat_account"] or 0) > 0:
            reasons.append("has_account")
        if int(r["cat_official"] or 0) > 0:
            reasons.append("has_official")
        if not reasons:
            continue
        address = r["sender"] or ""
        out.append(
            ProtectCandidate(
                sender=address,
                domain=_domain_of(address),
                count_total=int(r["count_total"]),
                count_unread=int(r["count_unread"] or 0),
                reply_count=reply_count,
                flagged_count=int(r["count_flagged"] or 0),
                last_reply_days=last_reply_days,
                last_seen=_iso_utc(r["last_ts"]),
                sample_subject=(r["sample_subject"] or "").strip(),
                reasons=reasons,
            )
        )
    return out


# ---------------------------------------------------------------------------
# compare_addresses_by_domain - the "two bilka addresses" tool
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AddressOnDomain:
    """One sender address living under a queried domain.

    Returned by ``compare_addresses_by_domain``. Lets the LLM see when a
    single brand (bilka.dk, elgiganten.dk, ...) uses several from-
    addresses for different purposes - typically receipts via
    ``noreply@bilka.dk`` and marketing via ``mail@nyheder.bilka.dk`` -
    and craft a split policy accordingly.
    """

    sender: str
    """Full email address."""
    local_part: str
    """The part before ``@`` - often the strongest semantic hint
    (``noreply`` vs ``nyheder`` vs ``kundeservice``)."""
    count_total: int
    count_unread: int
    count_30d: int
    reply_count: int
    flagged_count: int
    has_transactional: bool
    """``True`` if at least one subject from this address matches the
    transactional pattern. Cheap protect-flag at the address level."""
    last_seen: str
    sample_subject: str


def compare_addresses_by_domain(
    conn: sqlite3.Connection,
    domain: str,
    *,
    mailbox: str | None = "INBOX",
    window_days: int = 365,
    limit: int = 30,
) -> list[AddressOnDomain]:
    """List every from-address at ``domain`` (and its subdomains) side-by-side.

    Use when ``triage_table`` and ``protect_list`` between them suggest
    that one brand sends both junk and important mail - running this
    confirms whether the bad and good mail come from different
    addresses (split-policy possible) or the same address (full
    decision needed).

    Subdomain matching is automatic: querying ``"elgiganten.dk"`` also
    returns addresses under ``email.elgiganten.dk``,
    ``nyheder.elgiganten.dk`` etc. This is essential for the marketing-
    vs-receipts split case where the marketing list almost always sits
    on a subdomain while the receipts come from the bare domain.

    Args:
        domain: Bare domain (``"bilka.dk"`` or ``"@bilka.dk"`` - a
            leading ``@`` is stripped). Case-insensitive. All
            ``*.<domain>`` subdomains are included automatically.
        mailbox: Mailbox scope (default ``"INBOX"``). Pass ``None`` to
            span everything.
        window_days: Look-back for ``count_30d`` and reply analysis.
            Default 365 - wide enough to catch yearly receipts.
        limit: Max addresses returned. Default 30 (most domains have
            <5; cap is generous).

    Returns:
        Addresses ordered by ``count_total`` descending. Empty list if
        no addresses match the domain or any of its subdomains.
    """
    domain_norm = domain.lower().lstrip("@")
    mb_clause, mb_params = _mailbox_filter(conn, mailbox)
    tx_pattern = CATEGORIES["transactional"].pattern

    # Two LIKE patterns OR'd together cover the bare domain plus any
    # subdomain. Using ``%@%.<domain>`` instead of ``%@<domain>`` lets
    # us distinguish ``elgiganten.dk`` from ``notelgiganten.dk``.
    # Escape LIKE metacharacters in the caller-supplied domain: a stray
    # ``%``/``_`` would act as a wildcard and broaden the evidence to
    # unrelated senders. Real domains contain neither, but this is
    # external input. Review 2026-07-07.
    domain_like = (
        domain_norm.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    bare_pattern = f"%@{domain_like}"
    sub_pattern = f"%@%.{domain_like}"

    sql = f"""
        WITH {_ADDR_NORM_DEF},
        {_latest_subject_def(mb_clause)},
        reply_counts AS (
            SELECT an_r.addr AS addr_key, COUNT(*) AS reply_count
            FROM messages m_sent
            JOIN recipients r ON r.message = m_sent.ROWID
            JOIN addr_norm an_r ON an_r.rowid = r.address
            JOIN mailboxes mb_sent ON mb_sent.ROWID = m_sent.mailbox
            WHERE {_is_sent_sql(conn)}
              AND m_sent.deleted = 0
            GROUP BY an_r.addr
        )
        SELECT
            an.addr AS sender,
            COUNT(*) AS count_total,
            SUM(CASE WHEN m.read = 0 THEN 1 ELSE 0 END) AS count_unread,
            SUM(CASE WHEN m.date_received > strftime('%s','now',?)
                     THEN 1 ELSE 0 END) AS count_30d,
            SUM(CASE WHEN m.flagged = 1 THEN 1 ELSE 0 END) AS count_flagged,
            COALESCE(rc.reply_count, 0) AS reply_count,
            MAX(CASE WHEN s.subject REGEXP ? THEN 1 ELSE 0 END)
                AS has_transactional,
            MAX(m.date_received) AS last_ts,
            substr(latest.subject, 1, 100) AS sample_subject
        FROM messages m
        JOIN addr_norm an ON an.rowid = m.sender
        JOIN subjects s ON s.ROWID = m.subject
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        LEFT JOIN reply_counts rc ON rc.addr_key = an.addr
        LEFT JOIN latest ON latest.addr = an.addr
        WHERE m.deleted = 0
          AND (an.addr LIKE ? ESCAPE '\\' OR an.addr LIKE ? ESCAPE '\\')
          AND m.date_received > strftime('%s','now',?)
          {mb_clause}
        GROUP BY an.addr
        ORDER BY count_total DESC
        LIMIT ?
    """
    params: list[object] = [
        *mb_params,  # ``latest`` CTE
        "-30 days",  # count_30d window - fixed at 30 regardless of window_days
        tx_pattern,
        bare_pattern,
        sub_pattern,
        f"-{int(window_days)} days",
        *mb_params,
        int(limit),
    ]
    rows = conn.execute(sql, params).fetchall()
    out: list[AddressOnDomain] = []
    for r in rows:
        address = r["sender"] or ""
        local = address.split("@", 1)[0].lower() if "@" in address else address
        out.append(
            AddressOnDomain(
                sender=address,
                local_part=local,
                count_total=int(r["count_total"]),
                count_unread=int(r["count_unread"] or 0),
                count_30d=int(r["count_30d"] or 0),
                reply_count=int(r["reply_count"] or 0),
                flagged_count=int(r["count_flagged"] or 0),
                has_transactional=bool(r["has_transactional"]),
                last_seen=_iso_utc(r["last_ts"]),
                sample_subject=(r["sample_subject"] or "").strip(),
            )
        )
    return out


# ---------------------------------------------------------------------------
# find_recurring_charges - surface forgotten subscriptions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecurringChargeRow:
    """One detected recurring-charge stream.

    A *stream* is a ``(sender, subject_template)`` pair - NOT a sender
    alone. This is critical: a single high-volume sender like
    ``no_reply@email.apple.com`` typically carries 10+ unrelated
    subscription streams (iCloud, Apple One, AppleCare+, App Store
    in-app purchases, …) which each have their own cadence and own
    billing day. Grouping per-template isolates each stream so we can
    spot the monthly iCloud charge separately from the yearly Apple
    One charge.
    """

    sender: str
    domain: str
    subject_template: str
    """Normalised subject - digits and most numeric noise collapsed to
    ``#``. The bucket key. Example: ``"your icloud+ receipt #"``."""
    occurrence_count: int
    """Number of charge-shaped messages in this stream (this template
    from this sender) in the window."""
    cadence_days: float
    """Median interval between consecutive charges in this stream (days)."""
    cadence_label: str
    """One of ``monthly`` / ``quarterly`` / ``biannual`` / ``yearly``."""
    regularity: float
    """``1 - coefficient_of_variation`` clamped to [0, 1]. 1.0 = clockwork;
    0.0 = practically random. Streams below ~0.6 should be eyeballed."""
    first_seen: str
    last_seen: str
    days_since_last: int
    """How many days since the most recent charge in this stream. A
    monthly subscription where this exceeds 45 may have lapsed or been
    cancelled."""
    sample_subject: str
    """Most recent literal subject from this stream - useful for
    identifying which product/service the charge belongs to."""


# Numeric/template normalisation. We collapse runs of digits to ``#``
# because invoice numbers, dates, amounts, customer IDs all vary
# per-charge while the surrounding label text stays identical. This
# lets ``"Your invoice 4242"`` and ``"Your invoice 4243"`` bucket
# together but keeps ``"Your iCloud receipt"`` and
# ``"Your Apple One receipt"`` apart.
_SUBJECT_DIGIT_RE = re.compile(r"\d+")
_SUBJECT_HASH_COLLAPSE_RE = re.compile(r"#(?:\s*#)+")
_SUBJECT_WS_RE = re.compile(r"\s+")


def _subject_template(subject: str) -> str:
    """Collapse a literal subject into its bucket template.

    Lowercase + replace every digit-run with ``#`` + squash repeats.
    Returns ``""`` on empty input so the caller can skip the row.
    """
    if not subject:
        return ""
    s = subject.lower()
    s = _SUBJECT_DIGIT_RE.sub("#", s)
    s = _SUBJECT_HASH_COLLAPSE_RE.sub("#", s)
    s = _SUBJECT_WS_RE.sub(" ", s).strip()
    return s


# Cadence buckets keyed by (label, low_bound_days, high_bound_days).
# Tuned empirically against typical billing intervals; the bounds are
# wider than ±10% to absorb weekend-shifting and month-length variance.
_CADENCE_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("monthly", 25.0, 35.0),
    ("quarterly", 82.0, 98.0),
    ("biannual", 170.0, 195.0),
    ("yearly", 350.0, 380.0),
)


def _classify_cadence(median_days: float) -> str | None:
    """Map a median interval to a cadence label, or ``None`` if it
    falls outside every recognised bucket."""
    for label, lo, hi in _CADENCE_BUCKETS:
        if lo <= median_days <= hi:
            return label
    return None


def find_recurring_charges(
    conn: sqlite3.Connection,
    *,
    mailbox: str | None = None,
    window_days: int = 1100,
    min_occurrences: int = 3,
    min_regularity: float = 0.6,
    limit: int = 50,
) -> list[RecurringChargeRow]:
    """Detect recurring-charge streams (monthly/quarterly/biannual/yearly).

    Filters messages by a tight ``RECURRING_CHARGE_PATTERN`` (invoice,
    receipt, faktura, kvittering, subscription, fornyelse, …) - *not*
    the broader transactional pattern, which would over-report
    password-reset and shipment-shipped emails.

    Critically, charges are grouped per **(sender, subject_template)**
    pair, not per sender alone. A subject template is the literal
    subject with digit-runs collapsed to ``#`` so "Your iCloud receipt
    #4242" and "Your iCloud receipt #4243" bucket together but stay
    distinct from "Your Apple One receipt #999". This is what makes
    detection work for high-volume mixed senders like Apple or PayPal
    that carry many independent subscription streams from one address -
    each stream gets its own cadence analysis.

    For each ``(sender, template)`` bucket with ≥``min_occurrences``
    charges, the median interval is classified into a cadence bucket
    and kept if the regularity passes the threshold.

    Args:
        mailbox: Mailbox scope. Defaults to ``None`` (every mailbox) so
            archived receipts count - this is intentionally wider than
            the cleanup tools.
        window_days: Look-back window. Default 1100 (three years) so a
            yearly subscription shows with its three latest charges.
        min_occurrences: Need at least this many charges to even
            attempt cadence classification. Default 3.
        min_regularity: Reject senders whose timing is too erratic
            (regularity < this). Default 0.6.
        limit: Cap on returned rows.

    Returns:
        Ranked list. Sort key: ``days_since_last`` ASC (recent first),
        breaking ties by ``occurrence_count`` DESC. Empty list if
        nothing matches.

    Example:
        >>> find_recurring_charges(window_days=365)
        [{"sender": "billing@streaming.example",
          "domain": "streaming.example",
          "occurrence_count": 12, "cadence_days": 30.1,
          "cadence_label": "monthly", "regularity": 0.97,
          "first_seen": "2025-05-15", "last_seen": "2026-04-15",
          "days_since_last": 31,
          "sample_subject": "Receipt from Streaming Co"}]
    """
    mb_clause, mb_params = _mailbox_filter(conn, mailbox)
    # Group on ``lower(address)`` - Apple Mail stores the same logical
    # email under multiple ``addresses`` ROWIDs (one per display-name /
    # casing variant), so raw ``a.address`` splits one sender's charge
    # stream across rows and can drop each shard below
    # ``min_occurrences`` → recurring charges under-reported. Mirrors the
    # ``_ADDR_NORM_DEF`` convention every other grouped query uses.
    #
    # DISTINCT: Proton Bridge keeps each mail in INBOX and in All Mail.
    # Counted twice, every other interval is 0 days and the stream looks
    # irregular.
    sql = f"""
        SELECT DISTINCT
            lower(a.address) AS sender,
            m.date_received AS ts,
            substr(s.subject, 1, 100) AS subject
        FROM messages m
        JOIN addresses a ON a.ROWID = m.sender
        JOIN subjects s ON s.ROWID = m.subject
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        WHERE m.deleted = 0
          AND m.date_received > strftime('%s','now',?)
          AND s.subject REGEXP ?
          {mb_clause}
        ORDER BY sender, m.date_received
    """
    params: list[object] = [
        f"-{int(window_days)} days",
        RECURRING_CHARGE_PATTERN.pattern,
        *mb_params,
    ]
    rows = conn.execute(sql, params).fetchall()

    # Bucket per (sender, subject_template). Rows arrive sorted by
    # sender then ts ascending, so within each bucket the running
    # "last subject" is always the most recent literal observed subject
    # and the ts list is already in ascending order - no per-bucket
    # re-sort needed.
    from collections import defaultdict

    buckets: dict[tuple[str, str], dict[str, object]] = defaultdict(
        lambda: {"ts": [], "subject": ""}
    )
    for r in rows:
        sender = r["sender"] or ""
        if not sender:
            continue
        raw_subject = (r["subject"] or "").strip()
        template = _subject_template(raw_subject)
        if not template:
            continue
        b = buckets[(sender, template)]
        b["ts"].append(int(r["ts"]))  # type: ignore[union-attr]
        b["subject"] = raw_subject

    import statistics

    out: list[RecurringChargeRow] = []
    for (sender, template), b in buckets.items():
        ts_list: list[int] = b["ts"]  # type: ignore[assignment]
        n = len(ts_list)
        if n < min_occurrences:
            continue
        intervals_days = [(ts_list[i + 1] - ts_list[i]) / 86400.0 for i in range(n - 1)]
        if not intervals_days:
            continue
        median = statistics.median(intervals_days)
        label = _classify_cadence(median)
        if label is None:
            continue
        if len(intervals_days) >= 2:
            stdev = statistics.pstdev(intervals_days)
            cv = stdev / median if median > 0 else float("inf")
        else:
            cv = 0.0  # single interval ⇒ definitionally regular
        regularity = max(0.0, 1.0 - min(cv, 1.0))
        if regularity < min_regularity:
            continue
        days_since = _days_since(ts_list[-1]) or 0
        out.append(
            RecurringChargeRow(
                sender=sender,
                domain=_domain_of(sender),
                subject_template=template,
                occurrence_count=n,
                cadence_days=round(median, 1),
                cadence_label=label,
                regularity=round(regularity, 2),
                first_seen=_iso_utc(ts_list[0]),
                last_seen=_iso_utc(ts_list[-1]),
                days_since_last=days_since,
                sample_subject=b["subject"],  # type: ignore[arg-type]
            )
        )
    out.sort(key=lambda r: (r.days_since_last, -r.occurrence_count))
    return out[:limit]


# ---------------------------------------------------------------------------
# Sample-messages primitive - feeds the .emlx unsubscribe harvester
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SampleMessage:
    """A pointer to one on-disk ``.emlx`` for a given sender.

    Returned by :func:`sample_messages_for_sender`. The MCP tool layer
    feeds these into :func:`mailshepherd_mcp.emlx.locator.locate_emlx` to
    open the file and parse out ``List-Unsubscribe`` headers etc.
    """

    rowid: int
    """``messages.ROWID`` - the filename on disk is ``<rowid>.emlx``."""
    mailbox_url: str
    """Mailbox URL - narrows the locator's filesystem walk to the
    correct account-UUID subtree."""
    date_received: int
    """Unix timestamp - included so callers can prefer the freshest
    sample when N > 1."""
    subject: str
    """First 100 chars of the subject. Useful purely for debug /
    logging; not needed for opening the file."""


def sample_messages_for_sender(
    conn: sqlite3.Connection,
    sender_address: str,
    *,
    n: int = 3,
    mailbox: str | None = None,
) -> list[SampleMessage]:
    """Pick ``n`` representative messages for a sender.

    Used by :func:`extract_unsubscribe_links` (and later
    :func:`propose_policy`) to choose which ``.emlx`` files to open.
    Selection rules:

    * Spans every address-table ROWID for the lowercased email (Apple
      Mail's address denormalisation, see ``_ADDR_NORM_DEF``).
    * Unread messages first, then the most recent - a current newsletter
      is more likely to have a working unsubscribe URL than an old one.

    Args:
        sender_address: Exact email, case-insensitive.
        n: How many samples to return. Default 3.
        mailbox: Optional mailbox scope. ``None`` (default) spans every
            mailbox so archived messages remain candidates.

    Returns:
        Up to ``n`` :class:`SampleMessage` rows, most-interesting first.
        Empty list if the sender has no messages. ``n`` is clamped to
        1..50 - SQLite treats ``LIMIT -1`` as UNBOUNDED, so a negative
        tool argument would otherwise make the caller parse every
        .emlx for the sender. Review 2026-07-07.
    """
    n = max(1, min(int(n), 50))
    addr_rows = conn.execute(
        "SELECT ROWID FROM addresses WHERE lower(address) = ?",
        (sender_address.lower(),),
    ).fetchall()
    if not addr_rows:
        return []
    addr_ids = [int(r["ROWID"]) for r in addr_rows]
    placeholders = ",".join("?" * len(addr_ids))

    mb_clause, mb_params = _mailbox_filter(conn, mailbox)

    sql = f"""
        SELECT
            m.ROWID AS rowid,
            mb.url AS mailbox_url,
            m.date_received AS ts,
            substr(s.subject, 1, 100) AS subject
        FROM messages m
        JOIN subjects s ON s.ROWID = m.subject
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        WHERE m.deleted = 0
          AND m.sender IN ({placeholders})
          {mb_clause}
        ORDER BY m.read ASC, m.date_received DESC
        LIMIT ?
    """
    params: list[object] = [*addr_ids, *mb_params, int(n)]
    rows = conn.execute(sql, params).fetchall()
    return [
        SampleMessage(
            rowid=int(r["rowid"]),
            mailbox_url=r["mailbox_url"] or "",
            date_received=int(r["ts"] or 0),
            subject=(r["subject"] or "").strip(),
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Bulk-action candidate selection - feeds actions/bulk.py
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MessageRef:
    """One message selected as a candidate for a bulk action.

    Carries everything ``actions/bulk.py`` needs to:

    1. address the message in AppleScript (``rowid``, checked against
       ``message_id``),
    2. locate the ``.emlx`` on disk (``rowid`` + ``mailbox_url``) when the
       index has no ``message_id`` for it,
    3. record an audit row in the snapshot DB (``mailbox_url`` +
       ``mailbox_account_uuid`` for the undo round-trip).
    """

    rowid: int
    mailbox_url: str
    mailbox_account_uuid: str
    """Netloc portion of ``mailbox_url`` - the account UUID. Used by
    the locator to narrow its walk and by the snapshot schema."""
    mailbox_name: str
    """Last URL segment (percent-decoded). ``INBOX``, ``Archive``, ..."""
    date_received: int
    subject: str
    """Full subject, never passed to AppleScript. Must stay untruncated:
    ``bulk_action``'s transactional guard scans it, and a keyword past a
    display cut-off (e.g. "Invoice" at char 101) would slip through.
    Review 2026-10-14."""
    message_id: str = ""
    """RFC 5322 Message-ID header as stored in the index
    (``message_global_data.message_id_header``), not cleaned up. ``""`` when
    the index has none. Not ``messages.message_id``: that is an integer."""
    has_unsubscribe: bool = False
    """Mail saw an unsubscribe link (``unsubscribe_type > 0``). The best sign
    of a newsletter: in one real mailbox 4 % of 3,650 clear receipts had it.
    ``False`` proves nothing."""


def _message_refs(
    conn: sqlite3.Connection,
    where: str,
    params: list[object],
    *,
    limit: int | None = None,
) -> list[MessageRef]:
    """Run ``where`` over messages ``m`` in mailboxes ``mb``, newest first."""
    message_id_col, message_id_join = "''", ""
    if has_message_id_header(conn):
        message_id_col = "g.message_id_header"
        message_id_join = (
            "LEFT JOIN message_global_data g ON g.ROWID = m.global_message_id"
        )
    sql = f"""
        SELECT
            m.ROWID AS rowid,
            mb.url AS mailbox_url,
            m.date_received AS ts,
            s.subject AS subject,
            {message_id_col} AS message_id,
            m.unsubscribe_type > 0 AS has_unsubscribe
        FROM messages m
        JOIN subjects s ON s.ROWID = m.subject
        JOIN mailboxes mb ON mb.ROWID = m.mailbox
        {message_id_join}
        WHERE m.deleted = 0
          AND {where}
        ORDER BY m.date_received DESC
    """
    if limit is not None:
        sql, params = f"{sql} LIMIT ?", [*params, limit]
    out: list[MessageRef] = []
    for r in conn.execute(sql, params):
        url = r["mailbox_url"] or ""
        # parse_mailbox_url (NOT _split_url) so a top-level / "On My Mac"
        # mailbox yields account_uuid="" - the empty-string sentinel that
        # bulk_action/undo/sweep treat as top-level. _split_url's "(none)"
        # display placeholder is truthy and would break those paths.
        _, uuid, name = parse_mailbox_url(url)
        out.append(
            MessageRef(
                rowid=int(r["rowid"]),
                mailbox_url=url,
                mailbox_account_uuid=uuid,
                mailbox_name=name,
                date_received=int(r["ts"] or 0),
                subject=(r["subject"] or "").strip(),
                message_id=r["message_id"] or "",
                has_unsubscribe=bool(r["has_unsubscribe"]),
            )
        )
    return out


def _mailbox_places(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    """Every mailbox: its ROWID and its ``(account_uuid, name)``."""
    return {
        int(r["ROWID"]): parse_mailbox_url(r["url"] or "")[1:]
        for r in conn.execute("SELECT ROWID, url FROM mailboxes")
    }


def messages_in_mailbox(
    conn: sqlite3.Connection, account_uuid: str, mailbox: str
) -> list[MessageRef]:
    """Every message in exactly this mailbox of exactly this account."""
    ids = [
        str(rowid)
        for rowid, place in _mailbox_places(conn).items()
        if place == (account_uuid, mailbox)
    ]
    return _message_refs(conn, f"m.mailbox IN ({', '.join(ids)})", [])


def _proton_views(conn: sqlite3.Connection) -> list[int]:
    """Mailboxes where Proton Bridge shows mail that has its home elsewhere.

    Bridge puts a copy of every message in ``All Mail``, also of mail in
    Trash, and one more in ``Labels/<name>`` for each label. A message leaves
    its folder only when the copy in that folder is moved. Gmail is not hit:
    its All Mail lies under ``[Gmail]/``.
    """
    places = _mailbox_places(conn)
    proton = {account for account, name in places.values() if name == "All Mail"}
    return [
        rowid
        for rowid, (account, name) in places.items()
        if account in proton and (name == "All Mail" or name.startswith("Labels/"))
    ]


def messages_for_sender_bulk(
    conn: sqlite3.Connection,
    sender_address: str,
    *,
    mailbox: str | None = None,
    max_messages: int | None = None,
    older_than_days: int | None = None,
    uncategorised_only: bool = False,
    exclude_flagged: bool = True,
    exclude_mcp_trashed: bool = True,
    account_uuid: str | None = None,
) -> list[MessageRef]:
    """Pick messages from ``sender_address`` for a bulk action.

    Mail in a Trash mailbox is never picked, whatever ``mailbox`` says, and
    neither are Proton's extra copies (:func:`_proton_views`).
    All filters are AND-combined. Spans every ROWID for the lowercased
    address (Apple Mail's address denormalisation, see
    ``_ADDR_NORM_DEF``).

    Args:
        sender_address: Exact email, case-insensitive.
        mailbox: Optional mailbox scope. ``None`` (default) spans every
            mailbox so archived junk also gets cleaned up.
        max_messages: Cap on returned rows. ``None`` = unbounded
            (rare - every real call passes a number).
        older_than_days: Only include messages whose ``date_received``
            is more than this many days ago. ``None`` = no age filter.
            Used by ``keep_subscribed_auto_dispose`` to leave recent
            marketing alone for a grace period.
        uncategorised_only: If True, exclude messages whose subject matches
            any of the four protect categories (transactional, account,
            personal, official). What is left is not all newsletters: check
            ``MessageRef.has_unsubscribe`` too.
        exclude_flagged: If True (default), drop messages the user has
            manually flagged in Mail.app. Belt-and-braces - by the time
            we're here the policy layer should already have routed
            flagged senders to ``protect``.
        exclude_mcp_trashed: If True (default), drop messages whose
            current mailbox URL contains the ``MCP-Trashed-`` prefix
            (i.e. messages already moved by a prior ``bulk_action``).
            Without this filter, a partial-result re-invocation would
            re-target already-moved messages and corrupt the snapshot
            audit log. See docs/architecture.md ("Concurrency and the
            snapshot database") and ``LABEL_PREFIX`` in ``actions.snapshot``.
        account_uuid: If given, restrict candidates to messages whose
            mailbox URL has this string as the account-UUID portion
            (``mailbox_url`` netloc). ``None`` (default) is no filter.
            Used by ``bulk_action`` when the LLM passes an explicit
            ``source_account`` to disambiguate multi-account senders.
            Empty string ``""`` matches local-only / top-level mailboxes
            (whose URLs have no netloc).

    Returns:
        List of :class:`MessageRef`, ordered newest first. Empty list
        if no candidates survived the filters.
    """
    addr_rows = conn.execute(
        "SELECT ROWID FROM addresses WHERE lower(address) = ?",
        (sender_address.lower(),),
    ).fetchall()
    if not addr_rows:
        return []
    addr_ids = [int(r["ROWID"]) for r in addr_rows]
    addr_placeholders = ",".join("?" * len(addr_ids))

    mb_clause, mb_params = _mailbox_filter(conn, mailbox)

    where_extra: list[str] = [
        f"AND NOT {_url_matches_any('mb.url', _TRASH_MAILBOX_URL_PATTERNS)}",
        f"AND m.mailbox NOT IN ({', '.join(map(str, _proton_views(conn)))})",
    ]
    extra_params: list[object] = []
    if older_than_days is not None:
        where_extra.append("AND m.date_received < strftime('%s','now',?)")
        extra_params.append(f"-{int(older_than_days)} days")
    if exclude_flagged:
        where_extra.append("AND m.flagged = 0")
    if exclude_mcp_trashed:
        # A partial-result re-invocation
        # of ``bulk_action`` must not re-target messages we already
        # moved into the temp mailbox last time. Mail.app updates
        # ``messages.mailbox`` on move; without this filter the
        # second call would see the moved rows again and write
        # broken snapshot rows pointing back to the temp folder.
        where_extra.append("AND mb.url NOT LIKE '%/MCP-Trashed-%'")
    if account_uuid is not None:
        if account_uuid == "":
            # Top-level / local-only: URLs with no account-UUID
            # segment. Real Apple Mail data shows top-level local
            # mailboxes as ``local:///<MailboxName>`` (no netloc
            # between the triple slashes). IMAP URLs always have a
            # UUID netloc. Match URLs that DON'T contain ``//UUID/``
            # or ``///UUID/`` - both shapes considered.
            where_extra.append(
                "AND mb.url NOT LIKE 'imap://%/%' AND mb.url NOT LIKE '%//%/%/%'"
            )
        else:
            # Match the account-UUID portion of mailbox_url's netloc.
            # URL shapes are ``imap://UUID/...`` (single-slash scheme,
            # double-slash before netloc) and ``local:///UUID/...``
            # (triple slash for the local case). The two LIKE
            # patterns cover both: the wildcard before ``//`` matches
            # the scheme prefix.
            # Escape LIKE metacharacters in the caller-supplied UUID:
            # a stray ``%``/``_`` would otherwise act as a wildcard and
            # broaden the candidate set to other accounts. Real UUIDs
            # contain neither, but this is external input.
            uuid_like = (
                account_uuid.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            where_extra.append(
                "AND (mb.url LIKE ? ESCAPE '\\' OR mb.url LIKE ? ESCAPE '\\')"
            )
            extra_params.append(f"%//{uuid_like}/%")
            extra_params.append(f"%///{uuid_like}/%")
    if uncategorised_only:
        where_extra.append(f"AND NOT ({_ANY_CATEGORY_SQL})")
        extra_params.extend(pat.pattern for pat in CATEGORIES.values())

    refs = _message_refs(
        conn,
        f"m.sender IN ({addr_placeholders}) {mb_clause} {' '.join(where_extra)}",
        [*addr_ids, *mb_params, *extra_params],
        limit=max_messages,
    )
    if account_uuid == "":
        # The SQL pre-filter above only excludes ``imap://`` and multi-segment
        # URLs; a single-path-segment ``pop://UUID/INBOX`` or
        # ``ews://UUID/INBOX`` matches NEITHER exclusion and would be
        # misclassified as top-level - bulk_action would then create the temp
        # mailbox top-level and issue a cross-store move (the
        # silent-AppleScript-failure mode). The canonical parser is the
        # authority; drop those here. Review 2026-07-07.
        refs = [ref for ref in refs if not ref.mailbox_account_uuid]
    return refs


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _domain_of(address: str) -> str:
    """Lowercase domain part of an email, or ``""`` if malformed."""
    return address.split("@", 1)[1].lower() if "@" in address else ""


def _iso_utc(ts: int | None) -> str:
    """Format a Unix timestamp as ``YYYY-MM-DD`` (UTC). ``None`` → ``""``."""
    if ts is None:
        return ""
    from datetime import datetime

    return datetime.fromtimestamp(int(ts), tz=UTC).date().isoformat()


def _days_since(ts: int | None) -> int | None:
    """Days between ``ts`` (Unix seconds) and now (UTC), floor. ``None``→``None``.

    Returns a non-negative integer; future timestamps clamp to 0 so a
    clock-skew anomaly never produces a negative "days since" value.
    """
    if ts is None:
        return None
    from datetime import datetime

    delta = datetime.now(tz=UTC) - datetime.fromtimestamp(int(ts), tz=UTC)
    return max(0, int(delta.total_seconds() // 86400))
