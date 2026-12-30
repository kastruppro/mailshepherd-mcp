"""Extract unsubscribe affordances from a parsed ``.emlx`` message.

We surface three orthogonal signals:

* ``List-Unsubscribe`` (RFC 2369) - one or more URIs separated by ``,``
  and wrapped in ``<...>``. May contain ``mailto:`` and/or ``https://``
  entries. The single most reliable unsubscribe channel: senders that
  advertise this header expect automated unsubscription.
* ``List-Unsubscribe-Post`` (RFC 8058) - the *one-click* opt-in. When
  present (value ``List-Unsubscribe=One-Click``) AND there's an
  ``https://`` URL in ``List-Unsubscribe``, a single HTTP POST to that
  URL with body ``List-Unsubscribe=One-Click`` unsubscribes the user.
  No follow-up confirmation, no captcha, no login. This is what we want
  to drive ``bulk_action`` from.
* ``List-ID`` + ``Precedence`` - fingerprints that confirm a message is
  bulk even when the unsubscribe header is missing or malformed.

If headers carry no usable URL we fall back to scanning the HTML body
for ``<a href="...unsubscribe...">`` anchors. This catches mailing
lists that don't ship a List-Unsubscribe header (still common in 2026
for SMB Mailchimp/HubSpot setups), but the result is lower-confidence
and the LLM/user should treat it as best-effort.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from .parser import ParsedEmlx

# Anchor href attributes whose link text or surrounding href contains
# any of these keywords are treated as unsubscribe candidates.
_UNSUB_HREF_KEYWORDS = (
    "unsubscribe",
    "opt-out",
    "optout",
    "remove",
    "afmeld",  # da/nl
    "abmelden",  # de
    "désinscrire",
    "desinscrire",  # fr (with and without accent)
)

# Cheap href harvester. We deliberately avoid pulling in BeautifulSoup
# for the common case - most unsubscribe links live in a tiny footer
# anchor and a regex on ``href="..."`` covers >95% of them. If the
# regex misses we just return what we have; the user can always click
# through manually.
#
# The anchor-text capture is BOUNDED (``.{0,2000}?`` instead of
# ``.*?``): with DOTALL, an unbounded lazy capture scans to
# end-of-input for every ``<a href>`` that lacks a closing ``</a>`` -
# a hostile multi-MB body with thousands of unclosed anchors turns the
# scan quadratic (minutes of CPU). 2000 chars is far beyond any real
# anchor text. Review 2026-07-07.
_HREF_RE = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*['"]([^'"]+)['"][^>]*?>(.{0,2000}?)</a>""",
    re.IGNORECASE | re.DOTALL,
)

# Cap the HTML we regex-scan. The .emlx parser allows bodies up to
# 25 MB; unsubscribe links live in the footer of NORMAL newsletters,
# which are well under this cap. Scanning attacker-sized bodies buys
# nothing and costs CPU. Review 2026-07-07.
_SCAN_BODY_MAX = 512_000


@dataclass(frozen=True)
class UnsubscribeInfo:
    """Result of extracting unsubscribe affordances from one message.

    ``http_urls`` and ``mailto`` are taken straight from the
    ``List-Unsubscribe`` header where possible; if that header is
    missing we fall back to scanning the HTML body. ``one_click`` is
    the RFC-8058 affordance and is the only thing safe to drive
    automatically - everything else requires a user click.
    """

    http_urls: list[str] = field(default_factory=list)
    """``https://`` (or ``http://``) URLs found in the header or body."""

    mailto: str = ""
    """First ``mailto:`` URI from the header - usually
    ``mailto:unsubscribe-...@list.example``. The user can send a blank
    email here from any client."""

    one_click: bool = False
    """``True`` when both ``List-Unsubscribe-Post:
    List-Unsubscribe=One-Click`` AND an ``https://`` URL are present.
    Per RFC 8058, a single HTTP POST to that URL is sufficient - no
    user interaction required."""

    list_id: str = ""
    """``List-ID`` header (lower-cased, stripped of ``<...>``). Identifies
    the mailing list independently of the From-address. Useful as a
    stable key for bulk-list classification across renames."""

    precedence: str = ""
    """``Precedence`` header value, lower-cased. Common values:
    ``bulk``, ``list``, ``junk``. Strong "this is automated" signal
    even on senders without a List-Unsubscribe header."""

    source: str = "none"
    """How the URLs were obtained. One of ``header`` (List-Unsubscribe),
    ``body`` (HTML scan fallback), or ``none`` (nothing found)."""


def extract_unsubscribe_info(parsed: ParsedEmlx) -> UnsubscribeInfo:
    """Pull every unsubscribe signal out of a parsed ``.emlx``.

    Header-first: if ``List-Unsubscribe`` parses cleanly we return that
    and ignore the body. Only when the header is absent or empty do we
    walk the HTML body for ``<a href>`` anchors whose URL or link text
    contains ``unsubscribe``/``opt-out``/``afmeld``/etc.

    The function never raises - a missing header just produces an
    "empty" :class:`UnsubscribeInfo`. Callers can detect that with
    ``info.source == "none"``.
    """
    h = parsed.headers
    list_id = _normalise_list_id(h.get("list-id", ""))
    precedence = h.get("precedence", "").strip().lower()
    one_click_post = h.get("list-unsubscribe-post", "").strip().lower()

    http_urls, mailto = _parse_list_unsubscribe(h.get("list-unsubscribe", ""))
    source = "header" if (http_urls or mailto) else "none"

    if source == "none" and parsed.html_body:
        body_urls = _scan_body_for_unsubscribe(parsed.html_body)
        if body_urls:
            http_urls = body_urls
            source = "body"

    # RFC 8058 one-click REQUIRES the URL to come from the
    # List-Unsubscribe HEADER (never a body-scraped anchor - a hostile
    # sender could otherwise designate an arbitrary body link as
    # auto-POSTable) and requires https. Review 2026-07-07.
    one_click = (
        source == "header"
        and any(u.lower().startswith("https://") for u in http_urls)
        and "one-click" in one_click_post
    )

    return UnsubscribeInfo(
        http_urls=http_urls,
        mailto=mailto,
        one_click=one_click,
        list_id=list_id,
        precedence=precedence,
        source=source,
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _parse_list_unsubscribe(raw: str) -> tuple[list[str], str]:
    """Parse the RFC 2369 ``List-Unsubscribe`` header value.

    Format is one or more ``<URI>`` entries comma-separated::

        <mailto:unsubscribe@example.com>, <https://example.com/u/abc>

    Whitespace and folding are tolerated. We return all ``http(s)://``
    URLs as a list and the first ``mailto:`` as a single string.
    """
    if not raw:
        return ([], "")

    http_urls: list[str] = []
    mailto = ""
    # Find every ``<...>`` group; if the sender forgot the brackets,
    # fall back to splitting on commas.
    matches = re.findall(r"<\s*([^>]+?)\s*>", raw)
    candidates = matches or [p.strip() for p in raw.split(",")]

    for raw_uri in candidates:
        uri = raw_uri.strip()
        if not uri:
            continue
        scheme = uri.split(":", 1)[0].lower() if ":" in uri else ""
        if scheme in ("http", "https"):
            if _looks_like_url(uri):
                http_urls.append(uri)
        elif scheme == "mailto" and not mailto:
            mailto = uri

    return (http_urls, mailto)


def _looks_like_url(uri: str) -> bool:
    """Cheap sanity-check on a URL so we don't surface obvious garbage.

    Mostly defends against trailing whitespace, unquoted ``\\n``, and
    relative paths that snuck through.
    """
    try:
        p = urlparse(uri)
    except ValueError:
        return False
    # Restrict to http/https. ``scheme and netloc`` alone admits
    # ``javascript://``, ``file://``, ``ftp://`` etc. from untrusted email
    # bodies, which would then be surfaced as "unsubscribe" http_urls.
    # Review.
    return p.scheme in ("http", "https") and bool(p.netloc)


def _normalise_list_id(raw: str) -> str:
    """Strip ``<...>`` and human-readable prefix from a List-ID value.

    RFC 2919 form is ``"Human name" <list-id.host>``. We only want the
    bracketed identifier and lower-case it for stable matching.
    """
    if not raw:
        return ""
    m = re.search(r"<\s*([^>]+?)\s*>", raw)
    if m:
        return m.group(1).strip().lower()
    return raw.strip().lower()


def _scan_body_for_unsubscribe(html_body: str) -> list[str]:
    """Find ``<a href="...">unsubscribe</a>``-shaped links in HTML.

    Two passes:
    1. Anchors whose *visible text* mentions any unsubscribe keyword.
    2. Anchors whose *href* contains a keyword (catches buttons with
       generic text like "Click here").

    Returns a deduplicated list ordered by first occurrence. We cap at
    5 URLs to keep token cost predictable - newsletters with literally
    dozens of footer links are real and unhelpful.
    """
    if not html_body:
        return []
    # Bound the scan (see _SCAN_BODY_MAX) - footer links in real
    # newsletters sit far below this; only hostile bodies exceed it.
    html_body = html_body[:_SCAN_BODY_MAX]
    out: list[str] = []
    seen: set[str] = set()
    for m in _HREF_RE.finditer(html_body):
        href = m.group(1).strip()
        text = m.group(2)
        if not _looks_like_url(href):
            continue
        haystack = (href + " " + text).lower()
        if not any(k in haystack for k in _UNSUB_HREF_KEYWORDS):
            continue
        if href in seen:
            continue
        seen.add(href)
        out.append(href)
        if len(out) >= 5:
            break
    return out
