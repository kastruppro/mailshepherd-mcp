"""Triage tools - the heart of the junk-cleanup workflow.

These tools never return message bodies. They return aggregated rows
the LLM can survey cheaply. FastMCP turns the dataclasses from
:mod:`db.queries` into JSON, so a field added there reaches the client.
"""

from __future__ import annotations

from fastmcp import FastMCP

from ..db import connect, probe_schema, queries
from ..permissions import Permission
from ._meta import READ_ONLY, tags_for


def register(mcp: FastMCP) -> None:
    """Attach the triage tools to a FastMCP instance."""

    @mcp.tool(
        title="Top senders",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def triage_table(
        mailbox: str | None = "INBOX",
        min_count: int = 3,
        limit: int = 200,
        window_days: int = 30,
        unread_only: bool = False,
    ) -> list[queries.SenderRow]:
        """Group a mailbox by sender for bulk-cleanup triage.

        One SQL pass against the Envelope Index. Pre-computes
        ``unsub_likelihood`` server-side from Apple Mail's own signals
        (``unsubscribe_type``, ``automated_conversation``) plus
        local-part / domain heuristics, so the LLM can rank candidates
        without sampling any bodies.

        Args:
            mailbox: Mailbox name (matches the trailing path segment of
                ``mailboxes.url``). Defaults to ``"INBOX"``. Pass
                ``None`` to span every mailbox.
            min_count: Drop senders with fewer than this many messages.
                Defaults to 3.
            limit: Max rows returned. Defaults to 200 - in practice
                this covers >90% of a 40K-message inbox by volume.
            window_days: Look-back for the ``count_30d`` field. Default 30.
            unread_only: If True, only count unread messages (use this
                when you want to focus on the actual cleanup backlog
                rather than historical traffic).

        Returns:
            List of sender rows ordered by ``count_unread`` then
            ``count_total`` descending. Each row is ~120 tokens.

        Example:
            >>> triage_table(limit=5, unread_only=True)
            [{"sender": "elgiganten@email.elgiganten.dk",
              "domain": "email.elgiganten.dk",
              "count_total": 1099, "count_unread": 1030,
              "count_30d": 42, "first_seen": "2023-04-11",
              "last_seen": "2026-05-15",
              "sample_subject": "Tilbud denne uge",
              "has_unsubscribe": true, "automated_ratio": 1.0,
              "unsub_likelihood": 0.9}, ...]
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.triage_table(
                conn,
                mailbox=mailbox,
                min_count=min_count,
                limit=limit,
                window_days=window_days,
                unread_only=unread_only,
            )

    @mcp.tool(
        title="Find buried important mail",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def find_buried_important(
        mailbox: str | None = "INBOX",
        window_days: int = 90,
        max_count_per_sender: int = 2,
        limit: int = 100,
    ) -> list[queries.ImportantRow]:
        """Surface low-volume senders with transactional-looking subjects.

        The inverse of ``triage_table``: find senders who appear rarely
        and whose latest subject matches patterns like
        ``invoice|receipt|order|password|verify|...`` (Danish + English).
        Run this BEFORE any bulk action so the LLM can build a
        protect-list of senders that must not be touched.

        Args:
            mailbox: Mailbox scope. Defaults to ``"INBOX"``.
            window_days: How far back to look. Default 90.
            max_count_per_sender: Skip senders with more messages than
                this in the window (those are bulk by definition).
            limit: Result cap. Default 100.

        Returns:
            List of high-signal low-volume senders. Each ~80 tokens.

        Example:
            >>> find_buried_important(limit=3)
            [{"sender": "no-reply@stripe.com",
              "domain": "stripe.com", "count_total": 1,
              "last_seen": "2026-05-14",
              "sample_subject": "Your invoice 1234 is ready"}, ...]
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.find_buried_important(
                conn,
                mailbox=mailbox,
                window_days=window_days,
                max_count_per_sender=max_count_per_sender,
                limit=limit,
            )

    @mcp.tool(
        title="Protect list",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def protect_list(
        mailbox: str | None = "INBOX",
        window_days: int = 365,
        low_volume_threshold: int = 5,
        limit: int = 300,
    ) -> list[queries.ProtectCandidate]:
        """Build the master protect list - the senders we must NOT touch.

        This is the *first* tool to run in any cleanup workflow. It
        combines four signals into a single ranked list:

        1. **Low-volume + transactional** - single-shot invoices,
           receipts, password resets, booking confirmations.
        2. **Has any transactional / account / official subject** at
           any volume. Catches the *club-mail* case: Elgiganten sends
           1000 marketing mails but also occasional order
           confirmations - that sender's order confirmations must be
           protected even if you eventually decide to silence the
           marketing.
        3. **You have replied** - sender appears as recipient in any
           Sent mailbox. Strong personal-relationship signal.
        4. **You have flagged** at least one message - explicit "I
           care" signal.

        Each result row carries a ``reasons`` list so the LLM can show
        the user *why* the sender qualifies and decide policy
        accordingly (full protect vs. "keep the receipts, dispose the
        marketing").

        Args:
            mailbox: Mailbox scope (default ``"INBOX"``). Reply
                detection always spans every Sent mailbox.
            window_days: Inbound look-back. Default 365 - protect
                signals should be generous; cleanup signals are
                aggressive.
            low_volume_threshold: At-or-below this count + transactional
                subject ⇒ ``low_volume_transactional`` reason. Default 5.
            limit: Result cap. Default 300.

        Returns:
            Sorted by signal strength (flagged > replied > many
            transactional subjects > recent). Each row ~150 tokens.

        Example:
            >>> protect_list(limit=2)
            [{"sender": "elgiganten@email.elgiganten.dk",
              "domain": "email.elgiganten.dk",
              "count_total": 1099, "count_unread": 1030,
              "reply_count": 0, "flagged_count": 0,
              "last_seen": "2026-05-15",
              "sample_subject": "Tilbud denne uge",
              "reasons": ["has_transactional"]},
             {"sender": "boss@work.example", ...,
              "reasons": ["flagged", "replied_recent"]}]
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.protect_list(
                conn,
                mailbox=mailbox,
                window_days=window_days,
                low_volume_threshold=low_volume_threshold,
                limit=limit,
            )

    @mcp.tool(
        title="Analyze sender",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def analyze_sender(
        sender: str,
        sample_n: int = 3,
        mailbox: str | None = None,
    ) -> queries.SenderAnalysis | None:
        """Deep dive on a single sender so you can pick a policy.

        Returns counts split by subject category (transactional /
        personal / account / official / marketing), reply history,
        flagged count, and a few sample subjects per matched category.
        Use this *after* ``protect_list`` or ``triage_table`` to
        confirm a sender's behaviour before deciding between
        ``unsubscribe_and_purge`` and ``keep_subscribed_auto_dispose``.

        The token cost is constant (~250 tokens) regardless of how
        many messages the sender has - samples are capped, counts are
        aggregates.

        Args:
            sender: Exact email address (case-insensitive). Use the
                value from ``triage_table.sender`` or
                ``protect_list.sender``.
            sample_n: Sample subjects per matched category. Default 3.
            mailbox: Scope. ``None`` (default) spans every mailbox so
                you see the full history; set to ``"INBOX"`` to focus
                on the active cleanup target.

        Returns:
            One object, or ``None`` if the address is unknown. The ``category_counts`` dict only contains
            categories with at least one match; ``category_samples``
            mirrors it.

        Example:
            >>> analyze_sender("elgiganten@email.elgiganten.dk")
            {"sender": "...", "count_total": 1099,
             "count_unread": 1030, "reply_count": 0,
             "has_replied": false,
             "category_counts": {"transactional": 4},
             "category_samples": {
                 "transactional": [
                     "Ordrebekræftelse #...", "Din ordre er sendt"]},
             "marketing_count": 1095, "unclear_count": 0,
             "automated_ratio": 1.0}
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.analyze_sender(
                conn, sender, sample_n=sample_n, mailbox=mailbox
            )

    @mcp.tool(
        title="Compare addresses by domain",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def compare_addresses_by_domain(
        domain: str,
        mailbox: str | None = "INBOX",
        window_days: int = 365,
        limit: int = 30,
    ) -> list[queries.AddressOnDomain]:
        """List every from-address at a domain side-by-side.

        Use this when ``triage_table`` and ``protect_list`` between them
        hint that a brand sends both junk and important mail (the
        classic ``noreply@bilka.dk`` vs ``mail@nyheder.bilka.dk``
        case). This tool confirms whether the marketing and the
        receipts come from different addresses - which means you can
        unsubscribe the marketing address without losing the receipts.

        Args:
            domain: Bare domain (``"bilka.dk"`` or ``"@bilka.dk"`` -
                a leading ``@`` is stripped). Case-insensitive.
            mailbox: Mailbox scope. Default ``"INBOX"``; pass ``None``
                to span everything (useful when receipts have been
                archived out of INBOX).
            window_days: Look-back. Default 365.
            limit: Cap on rows. Default 30.

        Returns:
            One row per address at the domain, ordered by
            ``count_total`` descending. Empty list if the domain has
            no senders in scope.

        Example:
            >>> compare_addresses_by_domain("bilka.dk")
            [{"sender": "mail@nyheder.bilka.dk",
              "local_part": "mail", "count_total": 466,
              "count_unread": 460, "count_30d": 18, "reply_count": 0,
              "flagged_count": 0, "has_transactional": False,
              "last_seen": "2026-05-15",
              "sample_subject": "Ugens tilbud"},
             {"sender": "noreply@bilka.dk", "local_part": "noreply",
              "count_total": 60, "count_unread": 2, "count_30d": 1,
              "reply_count": 0, "flagged_count": 0,
              "has_transactional": True, "last_seen": "2026-05-10",
              "sample_subject": "Din ordrebekræftelse"}]
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.compare_addresses_by_domain(
                conn,
                domain,
                mailbox=mailbox,
                window_days=window_days,
                limit=limit,
            )

    @mcp.tool(
        title="Find recurring charges",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def find_recurring_charges(
        mailbox: str | None = None,
        window_days: int = 1100,
        min_occurrences: int = 3,
        min_regularity: float = 0.6,
        limit: int = 50,
    ) -> list[queries.RecurringChargeRow]:
        """Surface recurring-charge streams - forgotten subscriptions.

        The inverse of cleanup. Detects subscription-shaped billing
        patterns: streaming, SaaS, charities, anything that has
        invoiced you on a recognisable cadence (monthly / quarterly /
        biannual / yearly).

        Grouping is per ``(sender, subject_template)``, NOT per sender.
        A subject template is the literal subject with digit-runs
        collapsed to ``#`` so ``"Your iCloud receipt #4242"`` and
        ``"Your iCloud receipt #4243"`` cluster together while
        ``"Your Apple One receipt #999"`` stays in its own bucket.
        This is what makes detection work on mixed-purpose senders
        like ``no_reply@email.apple.com`` that carry 10+ independent
        subscription streams from one address - each stream gets its
        own cadence analysis instead of being averaged into noise.

        Default scope is every mailbox because receipts are often
        archived out of INBOX.

        Args:
            mailbox: Mailbox scope. Default ``None`` - every mailbox.
            window_days: Look-back. Default 1100 (three years) so a
                yearly subscription has the three charges that
                ``min_occurrences`` asks for.
            min_occurrences: Minimum charges per (sender, template)
                stream to attempt cadence classification. Default 3.
            min_regularity: Reject erratic streams. Default 0.6 (range
                [0, 1] - 1.0 = clockwork).
            limit: Cap on returned rows. Default 50.

        Returns:
            Recent-first list of recurring-charge streams. Each row
            ~140 tokens.

        Example:
            >>> find_recurring_charges(window_days=365)
            [{"sender": "no_reply@email.apple.com",
              "domain": "email.apple.com",
              "subject_template": "your icloud+ receipt #",
              "occurrence_count": 12, "cadence_days": 30.1,
              "cadence_label": "monthly", "regularity": 0.97,
              "first_seen": "2025-05-15",
              "last_seen": "2026-04-15", "days_since_last": 31,
              "sample_subject": "Your iCloud+ receipt #4242"},
             {"sender": "no_reply@email.apple.com",
              "domain": "email.apple.com",
              "subject_template": "your apple one receipt #",
              "occurrence_count": 4, "cadence_days": 90.2,
              "cadence_label": "quarterly", "regularity": 0.94,
              ...}]
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.find_recurring_charges(
                conn,
                mailbox=mailbox,
                window_days=window_days,
                min_occurrences=min_occurrences,
                min_regularity=min_regularity,
                limit=limit,
            )
