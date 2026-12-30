#!/usr/bin/env python3
"""Diagnostic: print Apple Mail layout, schema, and a few sample counts.

Run this when you suspect Full Disk Access is missing or Apple changed
the Envelope Index schema in a new macOS release. It will either print
a clean report or fail loud with the exact remedy.

Usage:
    uv run python scripts/probe_mail_version.py
"""

from __future__ import annotations

import sys

from mailshepherd_mcp.config import FullDiskAccessError, find_mail_dir
from mailshepherd_mcp.db import connect, probe_schema
from mailshepherd_mcp.db.envelope import has_message_id_header
from mailshepherd_mcp.db.queries import list_accounts


def main() -> int:
    try:
        mv = find_mail_dir()
    except FullDiskAccessError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 2
    except FileNotFoundError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 3

    print(f"✅ Apple Mail data: {mv}")
    print(f"   Envelope Index: {mv.envelope_index}")
    print(
        f"   Exists: {mv.envelope_index.exists()} "
        f"(size {mv.envelope_index.stat().st_size / (1024 * 1024):.1f} MB)"
        if mv.envelope_index.exists()
        else "   Envelope Index missing - Apple Mail may not have synced yet."
    )
    print()

    try:
        with connect() as conn:
            schema = probe_schema(conn)
            print("✅ Schema probe OK. Required columns present in:")
            for table, cols in schema.items():
                print(f"   - {table:<12} ({len(cols)} columns)")

            print()
            if has_message_id_header(conn):
                filled, total = conn.execute(
                    "SELECT COUNT(NULLIF(g.message_id_header, '')), COUNT(*) "
                    "FROM messages m LEFT JOIN message_global_data g "
                    "ON g.ROWID = m.global_message_id WHERE m.deleted = 0"
                ).fetchone()
                print(f"✅ Message-ID in the index: {filled:,} of {total:,} messages")
            else:
                print("⚠️  No Message-ID in the index: bulk_action needs .emlx files")

            print()
            print("✅ Accounts:")
            for a in list_accounts(conn):
                print(
                    f"   - {a.account_id:<60}  "
                    f"{a.mailbox_count} mailboxes, "
                    f"{a.total_messages:>7,} total, "
                    f"{a.unread_messages:>7,} unread"
                )
    except Exception as e:
        print(f"❌ {type(e).__name__}: {e}", file=sys.stderr)
        return 4

    return 0


if __name__ == "__main__":
    sys.exit(main())
