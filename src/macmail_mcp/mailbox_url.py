"""Single source of truth for parsing Apple Mail mailbox URLs.

Mail.app stores mailbox URLs in two shapes:

* ``imap://<UUID>/Path/With%20Slashes`` - IMAP/EWS/POP accounts, where
  the account UUID is the netloc and the (percent-encoded) path is the
  mailbox name.
* ``local:///<UUID-or-name>/Folder`` - "On My Mac" / local mailboxes,
  where there is no netloc and the UUID (if any) lives in the path.

Before this module the same ``urlparse`` + ``partition("/")`` + ``unquote``
dance was hand-rolled in three places (``db/queries.py``,
``emlx/locator.py``, ``tools/actions.py``) which drifted (one returned
``"(none)"``/``"(root)"`` sentinels, the others ``""``). The drift was a
real bug: top-level local mailboxes ended up with a bogus ``"(none)"``
account UUID that broke ``bulk_action``/``undo``/``sweep``.

This helper is the canonical parser. Callers that need human-facing
display strings substitute their own placeholders on top of it.
"""

from __future__ import annotations

from urllib.parse import unquote, urlparse


def parse_mailbox_url(url: str) -> tuple[str, str, str]:
    """Return ``(scheme, account_uuid, mailbox_name)`` from a mailbox URL.

    * ``scheme`` - ``imap`` / ``local`` / ``ews`` / … (``"unknown"`` if
      the URL carries no scheme).
    * ``account_uuid`` - the account-UUID netloc, or ``""`` for
      top-level / "On My Mac" mailboxes that have no account segment.
      **Never a placeholder string** - empty string is the documented
      "top-level" sentinel used by ``bulk_action``/``undo``/``sweep``.
    * ``mailbox_name`` - the percent-decoded mailbox path (e.g.
      ``"INBOX"``, ``"Work/Projects"``), or ``""`` for the account root.

    The local-URL quirk (``local:///UUID/Folder`` puts the UUID in the
    path) is handled by promoting the first path segment to the netloc
    when the URL has no netloc but a multi-segment path.
    """
    parsed = urlparse(url)
    scheme = parsed.scheme or "unknown"
    netloc = parsed.netloc
    path = parsed.path.lstrip("/")
    # local:// URLs put the UUID into the path (e.g. local:///UUID/Folder).
    if not netloc and "/" in path:
        netloc, _, path = path.partition("/")
    name = unquote(path) if path else ""
    return scheme, netloc, name
