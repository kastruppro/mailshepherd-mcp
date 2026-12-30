"""A stand-in for Mail that does what the rendered scripts say.

It reads the script and changes the fixture index the way Mail changes the
real one, so a script that Mail would refuse fails here too. A fake that
always answers "moved" hid a search that has never worked in Mail.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from mailshepherd_mcp.actions import applescript
from mailshepherd_mcp.mailbox_url import parse_mailbox_url

_STRING = r'"((?:[^"\\]|\\.)*)"'
_ITEM = re.compile(rf"\{{(\d+), {_STRING}\}}")
_WANTED = "set wanted to "


def index_message_ids(
    envelope_db: Path,
    value: Callable[[int], str | None] = lambda r: f"<rowid-{r}@fixture.example>",
) -> None:
    """Give every message a header in Mail's ``message_global_data`` table.

    ``value`` maps a message rowid to its stored header.
    """
    with sqlite3.connect(envelope_db) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS message_global_data "
            "(ROWID INTEGER PRIMARY KEY, message_id INTEGER, message_id_header TEXT)"
        )
        for (rowid,) in conn.execute("SELECT ROWID FROM messages").fetchall():
            conn.execute(
                "INSERT OR REPLACE INTO message_global_data VALUES (?, 0, ?)",
                (rowid + 5000, value(rowid)),
            )
            conn.execute(
                "UPDATE messages SET global_message_id = ? WHERE ROWID = ?",
                (rowid + 5000, rowid),
            )
    conn.close()


def _unquote(literal: str) -> str:
    return re.sub(r"\\(.)", r"\1", literal)


class FakeMail:
    """Runs move, delete and make-mailbox scripts against the fixture index."""

    def __init__(self, envelope_db: Path) -> None:
        self.envelope_db = envelope_db
        self.scripts: list[str] = []
        self.refuse: dict[str, str] = {}
        """Message-ID -> the error Mail answers with for that message."""
        self.fail_on_script: dict[int, Exception] = {}
        """Number of the move/delete script (1 is the first) -> what it raises."""
        self.proton = False
        """Refuse top-level mailboxes and use ``Folders/``, like Proton Bridge."""
        self._acted = 0

    def run(self, script: str, *, timeout: int = 0) -> str:
        self.scripts.append(script)
        if re.search(r"whose .* is in ", script):
            raise applescript.AppleScriptError(
                "Mail got an error: Can't make {...} into type specifier. (-1700)"
            )
        if "make new mailbox" in script:
            return self._ensure_mailbox(script)
        self._acted += 1
        if error := self.fail_on_script.get(self._acted):
            raise error
        return self._act(script)

    # -- what the tests look at ------------------------------------------------

    def where(self, message_id: str) -> list[str]:
        """The mailboxes that hold a copy of ``message_id``, sorted."""
        with sqlite3.connect(self.envelope_db) as conn:
            urls = conn.execute(
                "SELECT mb.url FROM messages m "
                "JOIN mailboxes mb ON mb.ROWID = m.mailbox "
                "JOIN message_global_data g ON g.ROWID = m.global_message_id "
                "WHERE g.message_id_header = ?",
                (f"<{message_id}>",),
            ).fetchall()
        conn.close()
        return sorted(parse_mailbox_url(url)[2] for (url,) in urls)

    def add(self, account: str, mailbox: str, message_id: str) -> int:
        """Put a message in a mailbox and return its number."""
        with sqlite3.connect(self.envelope_db) as conn:
            subject = conn.execute(
                "INSERT INTO subjects (subject) VALUES ('stub')"
            ).lastrowid
            header = conn.execute(
                "INSERT INTO message_global_data (message_id_header) VALUES (?)",
                (f"<{message_id}>",),
            ).lastrowid
            rowid = conn.execute(
                "INSERT INTO messages (subject, mailbox, global_message_id, "
                "date_received) VALUES (?, ?, ?, 1700000000)",
                (subject, self._mailbox(conn, account, mailbox, create=True), header),
            ).lastrowid
        conn.close()
        assert rowid is not None
        return rowid

    # -- how it acts on a script -----------------------------------------------

    def _mailbox(
        self, conn: sqlite3.Connection, account: str, name: str, *, create: bool = False
    ) -> int | None:
        for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
            if parse_mailbox_url(url)[1:] == (account, name):
                return int(rowid)
        if not create:
            return None
        scheme = f"imap://{account}" if account else "local://"
        path = name.replace(" ", "%20")
        return conn.execute(
            "INSERT INTO mailboxes (url) VALUES (?)", (f"{scheme}/{path}",)
        ).lastrowid

    def _ensure_mailbox(self, script: str) -> str:
        name = _unquote(re.search(rf"exists mailbox {_STRING}", script)[1])
        account = re.search(rf"acctId is {_STRING}", script)
        if self.proton:
            name = f"Folders/{name}"
        with sqlite3.connect(self.envelope_db) as conn:
            self._mailbox(conn, account[1] if account else "", name, create=True)
        conn.close()
        return f"{name}\n"

    def _place(self, block: str, var: str) -> tuple[str, str] | None:
        """The (account, mailbox) that ``block`` binds to ``srcMbox``/``destMbox``."""
        found = re.search(rf"set {var}Mbox to mailbox {_STRING}( of \w+)?", block)
        if found is None:
            return None
        account = re.search(
            rf"set {var}Acct to missing value.*?acctId is {_STRING}", block, re.DOTALL
        )
        assert bool(account) == bool(found[2])
        return (account[1] if account else "", _unquote(found[1]))

    def _act(self, script: str) -> str:
        moved, failures = 0, []
        with sqlite3.connect(self.envelope_db) as conn:
            for block in script.split(_WANTED)[1:]:
                items = _ITEM.findall(block.splitlines()[0])
                assert items, "a script that asks for nothing"
                src, dest = self._place(block, "src"), self._place(block, "dest")
                assert src is not None
                src_id = self._mailbox(conn, *src)
                if dest is None:
                    assert "delete msg" in block
                    dest_id = self._mailbox(conn, src[0], "Trash", create=True)
                else:
                    assert "move msg to destMbox" in block
                    dest_id = self._mailbox(conn, *dest)
                for number, literal in items:
                    error = None
                    if src_id is None or dest_id is None:
                        error = "Mail got an error: Can't get mailbox. (-1728)"
                    else:
                        error = self._move(
                            conn, int(number), _unquote(literal), src_id, dest_id, block
                        )
                    if error is None:
                        moved += 1
                    else:
                        failures.append(f"FAIL:{number}\t{error}\n")
        conn.close()
        return f"{moved}|{len(failures)}\n{''.join(failures)}"

    def _move(
        self,
        conn: sqlite3.Connection,
        rowid: int,
        wanted_id: str,
        src: int,
        dest: int,
        block: str,
    ) -> str | None:
        row = conn.execute(
            "SELECT g.message_id_header FROM messages m "
            "JOIN message_global_data g ON g.ROWID = m.global_message_id "
            "WHERE m.ROWID = ? AND m.mailbox = ?",
            (rowid, src),
        ).fetchone()
        if row is None:
            return f"Mail got an error: Can't get message id {rowid}. (-1728)"
        checks_id = "if (message id of msg) is not msgId then error" in block
        if checks_id and (row[0] or "").strip("<>") != wanted_id:
            return "the number now belongs to another message"
        if wanted_id in self.refuse:
            return self.refuse[wanted_id]
        # A new number, so code that trusts the old one fails.
        columns = ", ".join(
            r[1] for r in conn.execute("PRAGMA table_info(messages)") if r[1] != "ROWID"
        )
        new = conn.execute(
            f"INSERT INTO messages ({columns}) "
            f"SELECT {columns} FROM messages WHERE ROWID = ?",
            (rowid,),
        ).lastrowid
        conn.execute("UPDATE messages SET mailbox = ? WHERE ROWID = ?", (dest, new))
        conn.execute("DELETE FROM messages WHERE ROWID = ?", (rowid,))
        return None
