"""Basic read tools: accounts and mailboxes.

These are intentionally small - they exist so an LLM can orient itself
("what accounts do I have, which mailbox holds the junk?") before
invoking the heavier ``triage_table``.
"""

from __future__ import annotations

from fastmcp import FastMCP

from ..db import connect, probe_schema, queries
from ..permissions import Permission
from ._meta import READ_ONLY, tags_for


def register(mcp: FastMCP) -> None:
    """Attach the basic read tools to a FastMCP instance."""

    @mcp.tool(
        title="List accounts",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def list_accounts() -> list[queries.Account]:
        """List Apple Mail accounts with message totals.

        Accounts are inferred from mailbox URL prefixes (Envelope Index
        has no explicit ``accounts`` table). Each entry includes the
        total and unread message counts so you can pick the right
        account to triage.

        Returns:
            List of accounts sorted by unread count descending.

        Example:
            >>> list_accounts()
            [{"account_id": "imap:1A2B3C4D-...", "scheme": "imap",
              "uuid": "1A2B3C4D-...", "mailbox_count": 14,
              "total_messages": 102094, "unread_messages": 38631}, ...]
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.list_accounts(conn)

    @mcp.tool(
        title="List mailboxes",
        tags=tags_for(Permission.READ),
        annotations=READ_ONLY,
    )
    def list_mailboxes(
        account_id: str | None = None,
    ) -> list[queries.Mailbox]:
        """List mailboxes (folders), optionally scoped to one account.

        Args:
            account_id: ``scheme:uuid`` as returned by
                ``list_accounts()``. ``None`` returns every mailbox
                across every account.

        Returns:
            List of mailboxes sorted by ``total_count`` descending.

        Example:
            >>> list_mailboxes()
            [{"rowid": 16, "account_id": "imap:...", "name": "All Mail",
              "url": "imap://.../All%20Mail",
              "total_count": 50913, "unread_count": 38725}, ...]
        """
        with connect() as conn:
            probe_schema(conn)
            return queries.list_mailboxes(conn, account_id=account_id)
