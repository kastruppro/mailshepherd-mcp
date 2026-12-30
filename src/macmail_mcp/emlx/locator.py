"""Locate the ``.emlx`` file backing an Envelope-Index message ROWID.

Apple Mail stores each message in a path of the form::

    <MAIL_ROOT>/<account-uuid>/<MailboxPath>.mbox/<internal-uuid>/Data/<a>/<b>/Messages/<rowid>.emlx

where ``<a>/<b>`` are single-digit shards derived from the rowid. The
exact sharding scheme is undocumented and varies between Apple Mail
versions, so we don't try to compute the path - we walk the relevant
``Messages`` directories instead. For a single mailbox the walk takes
<100 ms; for the whole MAIL_ROOT a few hundred ms at worst.

A small per-process cache maps (rowid, mailbox_url) → path so repeated
lookups during one harvest cost nothing after the first hit.
"""

from __future__ import annotations

import glob
import threading
from collections import OrderedDict
from pathlib import Path

from ..config import find_mail_dir
from ..mailbox_url import parse_mailbox_url


class EmlxNotFoundError(FileNotFoundError):
    """Raised when ``locate_emlx`` cannot find the file on disk.

    Common cause: the message has been moved or deleted in Mail.app
    between the Envelope Index read and our disk lookup. Callers should
    treat this as "skip" rather than a hard failure.
    """


# Bounded LRU. ``locate_emlx_bulk`` populates and reads this on every
# call; an unbounded dict grows linearly with the number of unique
# (mailbox_url, rowid) pairs across a long-running MCP server lifetime.
# 10K entries covers a generous working set (the typical bulk_action
# touches ~200-700 messages).
_PATH_CACHE_MAX = 10_000
_PATH_CACHE: OrderedDict[tuple[str, int], Path] = OrderedDict()
# The cache is a module-global mutated from worker threads: read tools
# (extract_unsubscribe_links / propose_policy) and bulk_action's
# resolver all run via ``asyncio.to_thread`` and do NOT hold
# MUTATION_LOCK. Unsynchronised ``get`` → ``move_to_end`` can race a
# concurrent ``popitem`` eviction and raise KeyError out of the tool.
# Review 2026-07-07.
_PATH_CACHE_LOCK = threading.Lock()


def _cache_get(key: tuple[str, int]) -> Path | None:
    """LRU-aware lookup. Moves the key to the most-recent position."""
    with _PATH_CACHE_LOCK:
        val = _PATH_CACHE.get(key)
        if val is not None:
            _PATH_CACHE.move_to_end(key)
        return val


def _cache_set(key: tuple[str, int], value: Path) -> None:
    """LRU-aware insert. Evicts oldest when at capacity."""
    with _PATH_CACHE_LOCK:
        if key in _PATH_CACHE:
            _PATH_CACHE.move_to_end(key)
            _PATH_CACHE[key] = value
            return
        if len(_PATH_CACHE) >= _PATH_CACHE_MAX:
            _PATH_CACHE.popitem(last=False)  # evict oldest
        _PATH_CACHE[key] = value


def locate_emlx(
    rowid: int,
    *,
    mailbox_url: str | None = None,
    mail_root: Path | None = None,
) -> Path:
    """Find the ``.emlx`` file for an Envelope-Index message ROWID.

    Args:
        rowid: The ``messages.ROWID`` from the Envelope Index. The
            on-disk filename is ``<rowid>.emlx`` (sometimes
            ``<rowid>.partial.emlx`` for messages with externalised
            attachments).
        mailbox_url: Optional mailbox URL (as stored in
            ``mailboxes.url``). When provided we narrow the walk to the
            account UUID + mailbox subtree - usually 10×-100× faster
            than walking the entire ``Mail/V*`` root.
        mail_root: Override the auto-detected ``~/Library/Mail/V*``
            root. Used in tests.

    Returns:
        Absolute path to the located file. Preference order:
        ``<rowid>.emlx`` > ``<rowid>.partial.emlx``.

    Raises:
        EmlxNotFoundError: No matching file under any candidate
            ``Messages/`` directory.
    """
    cache_key = (mailbox_url or "", int(rowid))
    cached = _cache_get(cache_key)
    if cached is not None and cached.exists():
        return cached

    root = mail_root if mail_root is not None else find_mail_dir().root
    search_roots = _candidate_search_roots(root, mailbox_url)

    # Look for the full file first; partial.emlx are stub headers with
    # the body still on the server - useful but less informative.
    targets = (f"{rowid}.emlx", f"{rowid}.partial.emlx")
    for sr in search_roots:
        if not sr.exists():
            continue
        for target in targets:
            for hit in sr.rglob(target):
                # Sanity check: must be under a Messages/ directory. The
                # ``Attachments`` subtree is named differently but
                # paranoia is cheap.
                if hit.parent.name == "Messages":
                    _cache_set(cache_key, hit)
                    return hit

    raise EmlxNotFoundError(
        f"no .emlx file for rowid={rowid} under {[str(p) for p in search_roots]}"
    )


def clear_cache() -> None:
    """Drop the in-memory locator cache. Mostly for tests."""
    with _PATH_CACHE_LOCK:
        _PATH_CACHE.clear()


def locate_emlx_bulk(
    refs: list[tuple[int, str]],
    *,
    mail_root: Path | None = None,
) -> dict[int, Path]:
    """Resolve many ``(rowid, mailbox_url)`` pairs in one pass per mailbox.

    The single-message :func:`locate_emlx` does an ``rglob`` per call.
    On a 40K-message mailbox that's fine for a handful of lookups but
    devastating for a bulk action: 700 candidates × one full walk each
    blows past the MCP client's tool timeout.

    This function groups the refs by ``mailbox_url`` and walks each
    mailbox tree **once**, building a single ``{rowid: path}`` dict for
    every ``.emlx`` (and ``.partial.emlx``) it encounters under a
    ``Messages/`` directory. Then it filters down to the requested
    rowids. Net effect on a 700-message bulk action: one walk instead of
    700, typically ~1s instead of 4+ minutes.

    Resolved paths are written back into the per-process cache so a
    subsequent :func:`locate_emlx` for the same ``(mailbox_url, rowid)``
    is free.

    Args:
        refs: List of ``(rowid, mailbox_url)`` pairs. Rows with empty
            ``mailbox_url`` fall back to a whole-``mail_root`` walk -
            slower, but never wrong.
        mail_root: Override the auto-detected ``~/Library/Mail/V*``
            root. Used in tests.

    Returns:
        ``{rowid: path}`` containing only the rowids we successfully
        located. Callers treat a missing rowid as "skip" (same semantics
        as :class:`EmlxNotFoundError` from the single-message variant).
    """
    if not refs:
        return {}

    root = mail_root if mail_root is not None else find_mail_dir().root

    # Group by mailbox_url so we walk each mailbox subtree exactly once.
    by_url: dict[str, set[int]] = {}
    for rowid, url in refs:
        by_url.setdefault(url or "", set()).add(int(rowid))

    out: dict[int, Path] = {}
    # Serve from cache first - bulk callers often hit the same rowid in
    # a follow-up pass (e.g. dry-run then apply).
    for url, wanted in by_url.items():
        for rowid in list(wanted):
            cached = _cache_get((url, rowid))
            if cached is not None and cached.exists():
                out[rowid] = cached
                wanted.discard(rowid)

    for url, wanted in by_url.items():
        if not wanted:
            continue
        search_roots = _candidate_search_roots(root, url or None)
        # Walk each candidate root once, indexing every Messages/*.emlx
        # file we see. The directory has typically O(mailbox-size)
        # entries so this is bounded by mailbox size, not refs count.
        for sr in search_roots:
            if not sr.exists() or not wanted:
                continue
            for hit in sr.rglob("*.emlx"):
                if hit.parent.name != "Messages":
                    continue
                # Stem looks like "<rowid>" or "<rowid>.partial".
                stem = hit.name
                # Strip suffixes - accept both .emlx and .partial.emlx.
                if stem.endswith(".partial.emlx"):
                    base = stem[: -len(".partial.emlx")]
                else:
                    base = stem[: -len(".emlx")]
                try:
                    rid = int(base)
                except ValueError:
                    continue
                if rid not in wanted:
                    continue
                # Prefer the full .emlx over .partial.emlx on collisions.
                existing = out.get(rid)
                if existing is not None and not existing.name.endswith(".partial.emlx"):
                    continue
                out[rid] = hit
                _cache_set((url, rid), hit)
                # Only stop searching once we have the non-partial; the
                # partial counts as "found" but a later full match wins.
                if not hit.name.endswith(".partial.emlx"):
                    wanted.discard(rid)

    return out


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _candidate_search_roots(mail_root: Path, mailbox_url: str | None) -> list[Path]:
    """Return one or more directories to ``rglob`` under.

    When we know the mailbox URL we can usually pin the search to a
    single account-UUID directory plus the specific mailbox subtree.
    Without a URL we have no choice but to search the whole mail root.
    """
    if not mailbox_url:
        return [mail_root]

    # Canonical parser handles the local:/// UUID-in-path quirk.
    _, netloc, mailbox_name = parse_mailbox_url(mailbox_url)
    if not netloc:
        return [mail_root]

    # Real Apple Mail names account directories like
    # ``<UUID>@<server>`` or just ``<UUID>``. Match both.
    candidates: list[Path] = []
    for entry in _safe_iterdir(mail_root):
        if not entry.is_dir():
            continue
        name = entry.name
        # Exact ``<UUID>`` or ``<UUID>@<server>`` ONLY. A bare
        # ``startswith(netloc)`` over-matches sibling directories
        # (``Work`` would match ``Work-old``/``Workspace@imap…``) and
        # can resolve a DIFFERENT account's .emlx → wrong Message-ID →
        # AppleScript targets the wrong message. Review
        # 2026-07-07.
        if name == netloc or name.startswith(f"{netloc}@"):
            if mailbox_name:
                # Look for ``<MailboxName>.mbox`` somewhere under the
                # account directory. Nested folders are possible
                # (``Work/Projects/Q1.mbox``) so we do a shallow rglob
                # for ``*.mbox`` instead of joining the path directly.
                last = mailbox_name.rsplit("/", 1)[-1]
                # Escape glob metacharacters: mailbox names legitimately
                # contain ``[ ] * ?`` (e.g. ``Archived [2026]``), which
                # ``rglob`` would otherwise treat as fnmatch wildcards -
                # the literal directory then never matches and every
                # message in that mailbox is silently skipped
                # (resolvable=0). Review.
                safe_last = glob.escape(last)
                mbox_candidates = [
                    p for p in entry.rglob(f"{safe_last}.mbox") if p.is_dir()
                ]
                # Don't fall back to the whole account dir when the
                # specific mailbox isn't there - the old fallback
                # caused 40K-file rglobs for missing mailboxes.
                # If the caller asked for a mailbox
                # that doesn't exist on this account, the right
                # answer is no candidates from this account.
                candidates.extend(mbox_candidates)
            else:
                candidates.append(entry)

    # If a mailbox_url was supplied but produced no candidates (the
    # account UUID didn't match any on-disk dir), return [] - walking
    # the whole mail_root would be a 40K-file rglob for nothing.
    # Only fall back to [mail_root] for the no-URL case, which is
    # handled earlier by the `if not netloc: return [mail_root]`
    # branch.
    return candidates


def _safe_iterdir(path: Path) -> list[Path]:
    """``path.iterdir`` that returns ``[]`` instead of raising on FDA errors.

    Falls back to an empty list when permission is denied so callers
    don't have to special-case the FDA-not-granted path (the surrounding
    ``find_mail_dir`` already produces a clear error in that case).
    """
    try:
        return list(path.iterdir())
    except (PermissionError, FileNotFoundError):
        return []
