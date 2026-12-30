"""Tests for the canonical mailbox-URL parser.

This single helper backs three call sites (``db/queries.py``,
``emlx/locator.py``, ``tools/actions.py``). The key invariant - the one
whose violation was a real bug - is that a top-level / local
mailbox yields ``account_uuid == ""`` (the empty-string "top-level"
sentinel ``bulk_action``/``undo``/``sweep`` rely on), NEVER a
placeholder like ``"(none)"``.
"""

from __future__ import annotations

import pytest

from mailshepherd_mcp.mailbox_url import parse_mailbox_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # IMAP: UUID is the netloc, path is the (decoded) mailbox name.
        ("imap://ABC-123/INBOX", ("imap", "ABC-123", "INBOX")),
        # Percent-encoded path decodes; nested mailbox names survive.
        (
            "imap://ABC-123/Sent%20Messages",
            ("imap", "ABC-123", "Sent Messages"),
        ),
        ("imap://ABC-123/Work/Projects", ("imap", "ABC-123", "Work/Projects")),
        # Account root (no path).
        ("imap://ABC-123/", ("imap", "ABC-123", "")),
        # local:///UUID/Folder - the UUID lives in the path, not netloc.
        ("local:///LOCAL-UUID/Archive", ("local", "LOCAL-UUID", "Archive")),
        # Scheme-less / empty inputs degrade gracefully.
        ("", ("unknown", "", "")),
    ],
)
def test_parse_mailbox_url_shapes(url: str, expected: tuple[str, str, str]) -> None:
    assert parse_mailbox_url(url) == expected


def test_top_level_local_mailbox_has_empty_account_uuid() -> None:
    """A top-level local mailbox must NOT get a ``(none)``-style
    placeholder for the account UUID - it must be the empty string, the
    sentinel ``bulk_action``/``undo``/``sweep`` treat as "top-level"."""
    # local:///MailboxName with no UUID segment: nothing before the only
    # path component, so there is no account UUID.
    _, uuid, name = parse_mailbox_url("local:///OnMyMacFolder")
    assert uuid == ""
    assert uuid != "(none)"
    assert name == "OnMyMacFolder"
