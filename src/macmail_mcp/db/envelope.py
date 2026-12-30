"""Read-only SQLite access to the Apple Mail Envelope Index.

Apple Mail keeps a live SQLite database at
``~/Library/Mail/V{N}/MailData/Envelope Index`` with WAL journaling.
We open it strictly read-only via the URI form ``mode=ro`` so we never
acquire write locks or alter Mail.app's state.

The schema is undocumented but stable across V8-V11 for the columns we
care about. ``probe_schema()`` verifies the expected columns exist and
raises ``EnvelopeSchemaError`` with a clear message otherwise - silent
fallback would feed the LLM empty results, which is worse than an
explicit failure.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..config import FullDiskAccessError, find_mail_dir

# Columns we depend on. If any are missing we refuse to start.
# Sourced from V10 on macOS Sequoia/Tahoe (May 2026).
REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "messages": frozenset(
        {
            "ROWID",
            "message_id",
            "global_message_id",
            "sender",
            "subject",
            "subject_prefix",
            "date_sent",
            "date_received",
            "mailbox",
            "flags",
            "read",
            "flagged",
            "deleted",
            "conversation_id",
            # Apple-computed signals we lean on heavily:
            "unsubscribe_type",
            "list_id_hash",
            "automated_conversation",
        }
    ),
    "addresses": frozenset({"ROWID", "address", "comment"}),
    "subjects": frozenset({"ROWID", "subject"}),
    "mailboxes": frozenset({"ROWID", "url", "total_count", "unread_count"}),
    "recipients": frozenset({"message", "address", "type"}),
}


class EnvelopeSchemaError(RuntimeError):
    """Raised when the Envelope Index schema is missing required columns.

    This usually means Apple changed the schema in a new macOS release.
    Carry the diagnostic info forward so we can fix it quickly.
    """


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open the Envelope Index strictly read-only via URI form.

    ``mode=ro`` lets SQLite cooperate with Mail.app's WAL writer - we
    see the latest committed state without taking any write locks.
    """
    if not db_path.exists():
        raise FileNotFoundError(
            f"Envelope Index not found at {db_path}. Has Apple Mail "
            f"been launched and finished its initial indexing?"
        )
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    # Modest busy timeout: WAL readers should never block, but be safe.
    conn.execute("PRAGMA busy_timeout = 2000")
    # SQLite has no built-in REGEXP - register a Python re.search shim
    # so queries.py can use `WHERE subject REGEXP :pattern`. Cached
    # compilation keeps the hot path fast over the ~36K-row subjects
    # table.
    conn.create_function("REGEXP", 2, _regexp_search, deterministic=True)
    return conn


_REGEXP_CACHE: dict[str, re.Pattern[str]] = {}


def _regexp_search(pattern: str | None, value: str | None) -> int:
    """SQLite REGEXP shim. Returns 1 if ``value`` matches, else 0.

    Patterns are compiled with ``re.IGNORECASE`` (matches our subject
    pattern conventions) and cached per process. ``None`` on either
    side short-circuits to 0 so the function never raises on NULL
    columns.
    """
    if pattern is None or value is None:
        return 0
    compiled = _REGEXP_CACHE.get(pattern)
    if compiled is None:
        compiled = re.compile(pattern, re.IGNORECASE)
        _REGEXP_CACHE[pattern] = compiled
    return 1 if compiled.search(value) else 0


@contextmanager
def connect(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Yield a read-only connection to the Envelope Index.

    Resolves ``~/Library/Mail/V*/MailData/Envelope Index`` if ``db_path``
    is omitted. Raises ``FullDiskAccessError`` if TCC blocks the read.

    Args:
        db_path: Optional explicit path (used in tests with fixture
            databases).

    Yields:
        ``sqlite3.Connection`` opened ``mode=ro``. Rows come back as
        ``sqlite3.Row`` so you can address columns by name.

    Example:
        >>> with connect() as conn:
        ...     row = conn.execute(
        ...         "SELECT COUNT(*) AS n FROM messages"
        ...     ).fetchone()
        ...     print(row["n"])
    """
    if db_path is None:
        try:
            db_path = find_mail_dir().envelope_index
        except FullDiskAccessError:
            raise

    conn = _connect_readonly(db_path)
    try:
        yield conn
    finally:
        conn.close()


def probe_schema(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Return a {table: [columns]} snapshot and verify required columns.

    Raises:
        EnvelopeSchemaError: If any table or required column is missing.
    """
    schema: dict[str, list[str]] = {}

    for table in REQUIRED_COLUMNS:
        rows = conn.execute(f"PRAGMA table_info({table!s})").fetchall()
        if not rows:
            raise EnvelopeSchemaError(
                f"Table '{table}' missing from Envelope Index. "
                f"The Mail data format may have changed."
            )
        cols = [r["name"] for r in rows]
        schema[table] = cols
        missing = REQUIRED_COLUMNS[table] - set(cols)
        if missing:
            raise EnvelopeSchemaError(
                f"Table '{table}' is missing required columns: "
                f"{sorted(missing)!r}. Found columns: {cols!r}."
            )

    return schema


def has_message_id_header(conn: sqlite3.Connection) -> bool:
    """Does this index store the RFC 5322 Message-ID as text?

    Optional, so it is not in ``REQUIRED_COLUMNS``: without it
    ``bulk_action`` reads the header from the ``.emlx`` file instead.
    """
    rows = conn.execute("PRAGMA table_info(message_global_data)").fetchall()
    return any(r["name"] == "message_id_header" for r in rows)


def has_labels(conn: sqlite3.Connection) -> bool:
    """Does this index say which labels a message has?

    Gmail messages are stored once, under ``[Gmail]/All Mail``. That they are
    also in the inbox or in Sent is only written in ``labels``. Optional, so
    it is not in ``REQUIRED_COLUMNS``.
    """
    rows = conn.execute("PRAGMA table_info(labels)").fetchall()
    return {"message_id", "mailbox_id"} <= {r["name"] for r in rows}


def probe_access(db_path: Path | None = None) -> dict[str, list[str]]:
    """Startup sanity check: can we read the Envelope Index, and is its
    schema what we expect?

    Opens a read-only connection (resolving the live
    ``~/Library/Mail/V*`` path when ``db_path`` is omitted) and runs
    :func:`probe_schema`. Returns the ``{table: [columns]}`` snapshot on
    success.

    Called at startup and by ``ping`` so a missing Full Disk Access grant
    is reported explicitly instead of degrading to "no results" (see
    docs/architecture.md): a server that returns empty triage tables
    would badly mislead the LLM.

    Raises:
        FullDiskAccessError: TCC blocks the read - the host process
            (Claude.app / Terminal / IDE) needs Full Disk Access.
        EnvelopeSchemaError: The DB opened but a required table/column
            is missing (Mail data format changed).
        sqlite3.Error: Any other connection-level failure.
    """
    with connect(db_path) as conn:
        return probe_schema(conn)
