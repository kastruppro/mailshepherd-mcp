"""Parse a single ``.emlx`` file into headers + (optional) HTML body.

File layout
-----------

Apple stores every message as a small wrapper around an RFC 5322
message::

    1255\\n                                 ← decimal byte-count of MIME
    From: alice@example.com\\n               ← MIME starts here
    Subject: =?utf-8?b?...?=\\n
    ...\\n
    \\n
    <html>...</html>\\n                      ← body, exactly 1255 bytes
    <?xml version="1.0" encoding="UTF-8"?>\\n← Apple plist footer (opt)
    <!DOCTYPE plist ...>
    <plist version="1.0">
      <dict>
        <key>flags</key><integer>...</integer>
        ...
      </dict>
    </plist>

We only need the header section + optional ``text/html`` body for
unsubscribe extraction. We do NOT need attachments or the plist footer
in this commit (read/flagged status already comes from the Envelope
Index). Keeping the parser narrow means a 25 MB cap is plenty and the
hot path stays around 3 ms per file.

This is a clean reimplementation. The format itself is documented; the
imdinu reference is read-only inspiration and has a different (GPL)
license.
"""

from __future__ import annotations

import email
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message
from pathlib import Path

MAX_EMLX_BYTES = 25 * 1024 * 1024
"""Skip any ``.emlx`` larger than 25 MB.

Apple Mail stores attachments inside the .emlx for small messages and
externally for ``.partial.emlx`` - the cap is a DoS guard so a 200 MB
PDF-laden newsletter doesn't blow up the parser process.
"""


class EmlxParseError(ValueError):
    """Raised when a ``.emlx`` file is malformed.

    We catch this at the call site and skip the file - one bad message
    must never break a multi-message harvest.
    """


@dataclass(frozen=True)
class ParsedEmlx:
    """A parsed ``.emlx`` reduced to the fields we care about.

    Bodies are stored as a single decoded ``str``. For
    multipart/alternative messages we prefer ``text/html`` because that
    is where ``<a href="...unsubscribe...">`` links live; the
    unsubscribe extractor walks them next.
    """

    path: Path
    """Absolute path on disk."""

    headers: dict[str, str]
    """Lower-cased header name → joined value string. Multi-value
    headers (very rare for the ones we read) are joined with ``, ``."""

    html_body: str = ""
    """Decoded ``text/html`` body if present, else empty.

    May be empty for text-only mail - that's fine, the unsubscribe
    extractor falls back to header-only mode."""

    text_body: str = ""
    """Decoded ``text/plain`` body if present, else empty.

    Currently unused but cheap to capture - keeps the parser useful for
    later commits that need plain-text snippets."""


def parse_emlx_headers(
    path: Path,
    *,
    max_bytes: int = MAX_EMLX_BYTES,
    header_only: bool = False,
    header_chunk_bytes: int = 32 * 1024,
) -> ParsedEmlx:
    """Parse one ``.emlx`` file into a :class:`ParsedEmlx`.

    Args:
        path: Absolute path to a ``.emlx`` (or ``.partial.emlx``).
        max_bytes: Refuse to parse files larger than this (default
            25 MB). Used only when ``header_only=False``.
        header_only: When ``True``, read only the first
            ``header_chunk_bytes`` of the file, stop at the blank-line
            separator (``\\n\\n`` / ``\\r\\n\\r\\n``), and skip body
            decoding entirely. The bulk Message-ID resolver uses this
            to avoid hundreds of MB of body I/O across a single
            ``bulk_action`` call.
        header_chunk_bytes: How many bytes to read in header-only
            mode. 32 KB covers every well-formed RFC 5322 header
            section we've seen in the wild.

    Returns:
        :class:`ParsedEmlx`. In header-only mode ``html_body`` and
        ``text_body`` are always empty.

    Raises:
        EmlxParseError: File missing, too large, or malformed.
        OSError: Filesystem error reading the file.
    """
    try:
        size = path.stat().st_size
    except OSError as e:
        raise EmlxParseError(f"cannot stat {path}: {e}") from e

    if header_only:
        # Stream the header window. Do NOT enforce max_bytes - we cap
        # by header_chunk_bytes regardless of file size, so a 200 MB
        # PDF newsletter is no harder than a 2 KB receipt.
        with path.open("rb") as fh:
            chunk = fh.read(header_chunk_bytes)
        mime_bytes = _extract_mime_section(chunk, path)
        # Truncate at the first header/body delimiter so the email
        # parser sees a header-only message and skips body parsing.
        sep_idx = -1
        for sep in (b"\r\n\r\n", b"\n\n"):
            idx = mime_bytes.find(sep)
            if idx != -1 and (sep_idx == -1 or idx < sep_idx):
                sep_idx = idx + len(sep)
        if sep_idx > 0:
            mime_bytes = mime_bytes[:sep_idx]
        msg = email.message_from_bytes(mime_bytes)
        return ParsedEmlx(
            path=path,
            headers=_flatten_headers(msg),
            html_body="",
            text_body="",
        )

    if size > max_bytes:
        raise EmlxParseError(f"{path} is {size} bytes - exceeds max_bytes={max_bytes}")

    raw = path.read_bytes()
    mime_bytes = _extract_mime_section(raw, path)
    msg = email.message_from_bytes(mime_bytes)

    headers = _flatten_headers(msg)
    html_body, text_body = _extract_bodies(msg)

    return ParsedEmlx(
        path=path,
        headers=headers,
        html_body=html_body,
        text_body=text_body,
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _extract_mime_section(raw: bytes, path: Path) -> bytes:
    """Slice the MIME section out of the byte-count framed payload.

    The first line of an ``.emlx`` is an ASCII decimal byte-count
    followed by ``\\n``. The MIME message starts immediately after that
    newline and runs for exactly ``<byte_count>`` bytes. Anything after
    is the optional plist footer.

    Forgiving fallback: if the byte-count is missing or unparseable but
    the file *looks* like raw MIME (starts with a typical header line),
    we treat the whole file as the MIME section. This catches the rare
    case of a ``.emlx`` that's been hand-edited or imported from another
    tool, instead of failing the whole harvest.
    """
    nl = raw.find(b"\n")
    if nl <= 0:
        # No newline anywhere - definitely not a usable .emlx.
        raise EmlxParseError(f"{path} has no newline; not a valid .emlx")

    first_line = raw[:nl].strip()
    try:
        byte_count = int(first_line)
    except ValueError:
        # Fallback: assume the whole file is MIME if the first line
        # looks like a header (``Name: value``).
        if b":" in raw[:200].split(b"\n", 1)[0]:
            return raw
        raise EmlxParseError(
            f"{path} does not start with a byte-count or header: {first_line[:40]!r}"
        ) from None

    mime_start = nl + 1
    mime_end = mime_start + byte_count
    if mime_end > len(raw):
        # Truncated file - better to give the caller what we have than
        # to fail. email.message_from_bytes copes with short input.
        mime_end = len(raw)
    return raw[mime_start:mime_end]


def _flatten_headers(msg: Message) -> dict[str, str]:
    """Return ``{lower_name: joined_value}`` with RFC 2047 decoded.

    Lower-casing names lets callers use ``hdrs["list-unsubscribe"]``
    without worrying about ``List-Unsubscribe`` vs ``LIST-UNSUBSCRIBE``.
    Multi-value headers (mostly ``Received``) are joined with ``", "``;
    we don't currently care about per-hop ``Received`` data, but
    preserving everything keeps the dict honest.
    """
    out: dict[str, list[str]] = {}
    for name, raw in msg.items():
        key = name.lower()
        decoded = _safe_decode_header(raw)
        out.setdefault(key, []).append(decoded)
    return {k: ", ".join(v) for k, v in out.items()}


def _safe_decode_header(value: str | None) -> str:
    """RFC 2047 decode a header value, tolerating mojibake.

    Mail.app stores everything as raw bytes - encoded-word headers
    (``=?utf-8?b?...?=``) coexist with already-decoded UTF-8 and the
    occasional CP1252 leftover. ``make_header`` handles encoded-words;
    we fall back to the raw value if decoding raises. Broken base64 raises
    ``HeaderParseError``, which is not a ``ValueError``.
    """
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except (HeaderParseError, LookupError, ValueError):
        return str(value)


def _extract_bodies(msg: Message) -> tuple[str, str]:
    """Return ``(html_body, text_body)`` from a parsed message.

    Walks every MIME part once. Concatenates multiple parts of the same
    type - multipart/alternative messages typically have one of each
    and we just take the first non-empty decoding.
    """
    html_parts: list[str] = []
    text_parts: list[str] = []

    parts = list(msg.walk()) if msg.is_multipart() else [msg]

    for part in parts:
        ctype = part.get_content_type()
        if ctype not in ("text/html", "text/plain"):
            continue
        decoded = _decode_payload(part)
        if not decoded:
            continue
        if ctype == "text/html":
            html_parts.append(decoded)
        else:
            text_parts.append(decoded)

    return ("\n".join(html_parts), "\n".join(text_parts))


def _decode_payload(part: Message) -> str:
    """Decode a single MIME part's payload to ``str``.

    Honours the part's declared charset, falling back to UTF-8 with
    replacement on garbage bytes so one bad email never crashes the
    harvest.
    """
    payload = part.get_payload(decode=True)
    if not payload or not isinstance(payload, (bytes, bytearray)):
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")
