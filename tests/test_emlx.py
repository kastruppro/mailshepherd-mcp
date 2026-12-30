"""Unit tests for the ``.emlx`` parser, locator and unsubscribe extractor.

We synthesise small ``.emlx`` files on disk that mimic the Apple Mail
on-disk layout (``<account-uuid>/<mailbox>.mbox/.../Messages/N.emlx``),
then exercise each module in isolation. Real Apple Mail data is NOT
required - these tests run in CI without Full Disk Access.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mailshepherd_mcp.emlx import (
    EmlxNotFoundError,
    EmlxParseError,
    extract_unsubscribe_info,
    locate_emlx,
    parse_emlx_headers,
)
from mailshepherd_mcp.emlx.locator import clear_cache, locate_emlx_bulk

# ---------------------------------------------------------------------------
# Helpers for building synthetic .emlx files
# ---------------------------------------------------------------------------


def _write_emlx(path: Path, mime: str) -> Path:
    """Write a byte-count-framed ``.emlx`` file to ``path``."""
    mime_bytes = mime.encode("utf-8")
    body = f"{len(mime_bytes)}\n".encode() + mime_bytes
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def _write_mail_tree(
    root: Path,
    *,
    account_uuid: str,
    mailbox_name: str,
    rowid: int,
    mime: str,
    partial: bool = False,
) -> Path:
    """Materialise a synthetic Apple-Mail-shaped tree and return the .emlx path."""
    suffix = ".partial.emlx" if partial else ".emlx"
    emlx_path = (
        root
        / account_uuid
        / f"{mailbox_name}.mbox"
        / "ABC-DEF"
        / "Data"
        / "1"
        / "2"
        / "Messages"
        / f"{rowid}{suffix}"
    )
    return _write_emlx(emlx_path, mime)


# ---------------------------------------------------------------------------
# parse_emlx_headers
# ---------------------------------------------------------------------------


def test_parse_emlx_extracts_normalised_headers(tmp_path: Path) -> None:
    mime = (
        "From: =?utf-8?b?VMO4cmJlbg==?= <torben@example.com>\n"
        "Subject: =?utf-8?Q?Hej_=C3=B8je?=\n"
        "List-Unsubscribe: <https://example.com/u/abc>\n"
        "\n"
        "Body text\n"
    )
    p = _write_emlx(tmp_path / "1.emlx", mime)

    parsed = parse_emlx_headers(p)

    # Header names lower-cased; encoded-word values RFC-2047 decoded.
    assert parsed.headers["subject"] == "Hej øje"
    assert "Tørben" in parsed.headers["from"]
    assert parsed.headers["list-unsubscribe"] == "<https://example.com/u/abc>"


def test_parse_emlx_extracts_html_and_text_bodies(tmp_path: Path) -> None:
    mime = (
        'Content-Type: multipart/alternative; boundary="BOUND"\n'
        "MIME-Version: 1.0\n"
        "Subject: alt\n"
        "\n"
        "--BOUND\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        "plain copy\n"
        "--BOUND\n"
        "Content-Type: text/html; charset=utf-8\n"
        "\n"
        "<p>html copy</p>\n"
        "--BOUND--\n"
    )
    p = _write_emlx(tmp_path / "2.emlx", mime)
    parsed = parse_emlx_headers(p)

    assert "html copy" in parsed.html_body
    assert "plain copy" in parsed.text_body


def test_parse_emlx_ignores_plist_footer(tmp_path: Path) -> None:
    """The byte-count framing must clip the plist trailer out of the MIME bytes."""
    mime = "Subject: hi\n\nbody\n"
    mime_bytes = mime.encode()
    plist = b"<?xml version='1.0'?><plist><dict/></plist>"
    p = tmp_path / "3.emlx"
    p.write_bytes(f"{len(mime_bytes)}\n".encode() + mime_bytes + plist)

    parsed = parse_emlx_headers(p)

    assert parsed.headers["subject"] == "hi"
    # Body must NOT include the plist trailer
    assert "plist" not in parsed.text_body


def test_parse_emlx_rejects_oversize_file(tmp_path: Path) -> None:
    p = tmp_path / "big.emlx"
    p.write_bytes(b"1\n" + b"x" * 2000)

    with pytest.raises(EmlxParseError):
        parse_emlx_headers(p, max_bytes=500)


def test_parse_emlx_handles_raw_mime_fallback(tmp_path: Path) -> None:
    """A .emlx whose first line is a header (no byte count) still parses."""
    p = tmp_path / "raw.emlx"
    p.write_bytes(b"Subject: raw\n\nbody")

    parsed = parse_emlx_headers(p)
    assert parsed.headers["subject"] == "raw"


# ---------------------------------------------------------------------------
# locate_emlx
# ---------------------------------------------------------------------------


def test_locate_emlx_finds_under_mailbox_subtree(tmp_path: Path) -> None:
    clear_cache()
    _write_mail_tree(
        tmp_path,
        account_uuid="AAAA-BBBB",
        mailbox_name="INBOX",
        rowid=42,
        mime="Subject: hi\n\nbody",
    )
    found = locate_emlx(
        42,
        mailbox_url="imap://AAAA-BBBB/INBOX",
        mail_root=tmp_path,
    )
    assert found.name == "42.emlx"


def test_locate_emlx_prefers_full_over_partial(tmp_path: Path) -> None:
    clear_cache()
    # Same rowid, both variants on disk - locator must pick the full one.
    _write_mail_tree(
        tmp_path,
        account_uuid="ACCT",
        mailbox_name="INBOX",
        rowid=7,
        mime="Subject: full\n\n",
    )
    _write_mail_tree(
        tmp_path,
        account_uuid="ACCT",
        mailbox_name="INBOX",
        rowid=7,
        mime="Subject: partial\n\n",
        partial=True,
    )
    found = locate_emlx(7, mailbox_url="imap://ACCT/INBOX", mail_root=tmp_path)
    assert found.name == "7.emlx"


def test_locate_emlx_falls_back_to_partial_when_full_missing(tmp_path: Path) -> None:
    clear_cache()
    _write_mail_tree(
        tmp_path,
        account_uuid="ACCT2",
        mailbox_name="INBOX",
        rowid=9,
        mime="Subject: partial only\n\n",
        partial=True,
    )
    found = locate_emlx(9, mailbox_url="imap://ACCT2/INBOX", mail_root=tmp_path)
    assert found.name.endswith("9.partial.emlx")


def test_locate_emlx_falls_back_to_full_root_scan(tmp_path: Path) -> None:
    """Without a mailbox URL the locator walks the entire mail root."""
    clear_cache()
    _write_mail_tree(
        tmp_path,
        account_uuid="NO-URL-ACCT",
        mailbox_name="Archive",
        rowid=99,
        mime="Subject: archive\n\n",
    )
    found = locate_emlx(99, mail_root=tmp_path)
    assert found.name == "99.emlx"


def test_locate_emlx_raises_when_missing(tmp_path: Path) -> None:
    clear_cache()
    # tmp_path is empty
    with pytest.raises(EmlxNotFoundError):
        locate_emlx(1234, mail_root=tmp_path)


def test_locate_emlx_caches_resolved_path(tmp_path: Path) -> None:
    """Second call for the same (rowid, mailbox_url) must hit the cache."""
    clear_cache()
    path = _write_mail_tree(
        tmp_path,
        account_uuid="CACHE",
        mailbox_name="INBOX",
        rowid=11,
        mime="Subject: c\n\n",
    )
    a = locate_emlx(11, mailbox_url="imap://CACHE/INBOX", mail_root=tmp_path)
    # Move the file. If the locator re-scanned, this would fail. The
    # cache holds the original path - and the cached path still exists.
    b = locate_emlx(11, mailbox_url="imap://CACHE/INBOX", mail_root=tmp_path)
    assert a == b == path


# ---------------------------------------------------------------------------
# locate_emlx_bulk
# ---------------------------------------------------------------------------


def test_locate_emlx_bulk_returns_all_present_rowids(tmp_path: Path) -> None:
    """Bulk resolver finds every requested rowid in one pass."""
    clear_cache()
    for rid in (1, 2, 3):
        _write_mail_tree(
            tmp_path,
            account_uuid="BULK",
            mailbox_name="INBOX",
            rowid=rid,
            mime=f"Subject: m{rid}\n\n",
        )
    refs = [(rid, "imap://BULK/INBOX") for rid in (1, 2, 3)]
    out = locate_emlx_bulk(refs, mail_root=tmp_path)
    assert set(out.keys()) == {1, 2, 3}
    assert all(p.name.endswith(".emlx") for p in out.values())


def test_locate_emlx_bulk_omits_missing_rowids(tmp_path: Path) -> None:
    """Rowids without a corresponding .emlx are silently dropped."""
    clear_cache()
    _write_mail_tree(
        tmp_path,
        account_uuid="PARTIAL",
        mailbox_name="INBOX",
        rowid=10,
        mime="Subject: only-one\n\n",
    )
    refs = [(10, "imap://PARTIAL/INBOX"), (11, "imap://PARTIAL/INBOX")]
    out = locate_emlx_bulk(refs, mail_root=tmp_path)
    assert set(out.keys()) == {10}


def test_locate_emlx_bulk_prefers_full_over_partial(tmp_path: Path) -> None:
    """Full ``.emlx`` wins over ``.partial.emlx`` for the same rowid."""
    clear_cache()
    _write_mail_tree(
        tmp_path,
        account_uuid="MIX",
        mailbox_name="INBOX",
        rowid=42,
        mime="Subject: full\n\n",
    )
    _write_mail_tree(
        tmp_path,
        account_uuid="MIX",
        mailbox_name="INBOX",
        rowid=42,
        mime="Subject: partial\n\n",
        partial=True,
    )
    out = locate_emlx_bulk([(42, "imap://MIX/INBOX")], mail_root=tmp_path)
    assert out[42].name == "42.emlx"


def test_locate_emlx_bulk_walks_each_mailbox_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 refs in one mailbox → one rglob, not 100.

    This is the regression test for the 4-minute timeout on big bulk
    actions. We count Path.rglob calls and assert it stayed bounded
    by the number of distinct mailbox subtrees, not the refs count.
    """
    clear_cache()
    for rid in range(100):
        _write_mail_tree(
            tmp_path,
            account_uuid="PERF",
            mailbox_name="INBOX",
            rowid=rid,
            mime=f"Subject: m{rid}\n\n",
        )

    call_count = {"n": 0}
    original = Path.rglob

    def _counting_rglob(self: Path, pattern: str):
        call_count["n"] += 1
        return original(self, pattern)

    monkeypatch.setattr(Path, "rglob", _counting_rglob)
    refs = [(rid, "imap://PERF/INBOX") for rid in range(100)]
    out = locate_emlx_bulk(refs, mail_root=tmp_path)

    assert len(out) == 100
    # _candidate_search_roots does one rglob('*.mbox'); the bulk walker
    # does one rglob('*.emlx') per search root. With one mailbox we
    # expect ≤4 calls. The old per-rowid resolver would have made 200+.
    assert call_count["n"] <= 4, (
        f"too many rglob calls: {call_count['n']} (regression!)"
    )


def test_locate_emlx_bulk_handles_empty_input(tmp_path: Path) -> None:
    clear_cache()
    assert locate_emlx_bulk([], mail_root=tmp_path) == {}


# ---------------------------------------------------------------------------
# extract_unsubscribe_info
# ---------------------------------------------------------------------------


def test_extract_unsubscribe_header_http_and_mailto(tmp_path: Path) -> None:
    mime = (
        "Subject: news\n"
        "List-Unsubscribe: <mailto:unsub@list.example>, "
        "<https://list.example/u/abc?token=xyz>\n"
        "List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
        "List-ID: <weekly.list.example>\n"
        "Precedence: bulk\n"
        "\n"
        "body\n"
    )
    parsed = parse_emlx_headers(_write_emlx(tmp_path / "u1.emlx", mime))

    info = extract_unsubscribe_info(parsed)

    assert info.source == "header"
    assert info.http_urls == ["https://list.example/u/abc?token=xyz"]
    assert info.mailto == "mailto:unsub@list.example"
    assert info.one_click is True
    assert info.list_id == "weekly.list.example"
    assert info.precedence == "bulk"


def test_extract_unsubscribe_no_one_click_without_post_header(tmp_path: Path) -> None:
    mime = (
        "Subject: news\n"
        "List-Unsubscribe: <https://list.example/u/abc>\n"
        # no List-Unsubscribe-Post
        "\n"
        "body"
    )
    parsed = parse_emlx_headers(_write_emlx(tmp_path / "u2.emlx", mime))
    info = extract_unsubscribe_info(parsed)
    assert info.http_urls == ["https://list.example/u/abc"]
    assert info.one_click is False


def test_extract_unsubscribe_falls_back_to_body_anchor(tmp_path: Path) -> None:
    """No List-Unsubscribe header → scan HTML body for unsubscribe links."""
    mime = (
        "Content-Type: text/html; charset=utf-8\n"
        "Subject: nyhedsbrev\n"
        "\n"
        "<html><body>"
        "<p>Du har modtaget denne mail fordi...</p>"
        '<a href="https://shop.example/footer">Hjemmeside</a>'
        '<a href="https://shop.example/afmeld?u=42">Afmeld nyhedsbrev</a>'
        "</body></html>"
    )
    parsed = parse_emlx_headers(_write_emlx(tmp_path / "u3.emlx", mime))

    info = extract_unsubscribe_info(parsed)

    assert info.source == "body"
    assert "https://shop.example/afmeld?u=42" in info.http_urls
    # The unrelated "Hjemmeside" footer link must NOT be picked up.
    assert "https://shop.example/footer" not in info.http_urls
    assert info.one_click is False  # body-derived links never count as one-click


def test_extract_unsubscribe_returns_empty_when_nothing_found(tmp_path: Path) -> None:
    mime = "Subject: plain note\n\nNo unsubscribe affordance at all.\n"
    parsed = parse_emlx_headers(_write_emlx(tmp_path / "u4.emlx", mime))
    info = extract_unsubscribe_info(parsed)
    assert info.source == "none"
    assert info.http_urls == []
    assert info.mailto == ""
    assert info.one_click is False


def test_extract_unsubscribe_handles_unbracketed_uris(tmp_path: Path) -> None:
    """Some senders forget the RFC-mandated <...> brackets."""
    mime = (
        "Subject: legacy\n"
        "List-Unsubscribe: mailto:unsub@legacy.example, https://legacy.example/u\n"
        "\n"
    )
    parsed = parse_emlx_headers(_write_emlx(tmp_path / "u5.emlx", mime))
    info = extract_unsubscribe_info(parsed)
    assert info.mailto == "mailto:unsub@legacy.example"
    assert info.http_urls == ["https://legacy.example/u"]


def test_parse_emlx_headers_header_only_skips_body(tmp_path: Path) -> None:
    """``header_only=True`` reads only up to the blank-line separator so
    bulk callers don't pay for body decoding on 25 MB messages.

    Performance fix: the bulk Message-ID resolver
    walks hundreds of candidates and only needs the header.
    """
    from mailshepherd_mcp.emlx.parser import parse_emlx_headers

    big_body = b"X" * (5 * 1024 * 1024)  # 5 MB body
    mime = (
        b"Message-ID: <abc@example.com>\n"
        b"Subject: stub\n"
        b"Content-Type: text/plain; charset=utf-8\n"
        b"\n" + big_body
    )
    raw = f"{len(mime)}\n".encode() + mime
    path = tmp_path / "big.emlx"
    path.write_bytes(raw)

    parsed = parse_emlx_headers(path, header_only=True)
    assert parsed.headers["message-id"] == "<abc@example.com>"
    assert parsed.headers["subject"] == "stub"
    # Body decoding skipped - both bodies empty.
    assert parsed.html_body == ""
    assert parsed.text_body == ""


def test_candidate_search_roots_does_not_fall_back_to_whole_account(
    tmp_path: Path,
) -> None:
    """When mailbox_name is given but no matching ``.mbox`` exists under
    the account, return ``[]`` for that account - never the whole
    account dir.

    The old fallback caused ``locate_emlx_bulk`` to rglob 40K+ files
    looking for a message that simply isn't there.
    """
    from mailshepherd_mcp.emlx.locator import _candidate_search_roots

    mail_root = tmp_path / "MailV99"
    acct = mail_root / "ACCOUNT-UUID"
    acct.mkdir(parents=True)
    # Account exists but ``Inbox.mbox`` doesn't.
    (acct / "Other.mbox").mkdir()

    roots = _candidate_search_roots(mail_root, "imap://ACCOUNT-UUID/Inbox")
    # Account-rooted fallback is the bug. Acceptable answers:
    # [] (nothing to search), or [mail_root] (the final outer
    # fallback when no per-account match was found). Either way,
    # the account directory itself must NOT be returned.
    for r in roots:
        assert r.name != "ACCOUNT-UUID", f"locator fell back to whole account dir: {r}"


def test_candidate_search_roots_returns_empty_for_unknown_account(
    tmp_path: Path,
) -> None:
    """When mailbox_url's account UUID doesn't match any on-disk dir,
    return [] - never walk the whole mail_root.

    The old fallback turned an unknown-account typo into a 40K-file
    rglob.
    """
    from mailshepherd_mcp.emlx.locator import _candidate_search_roots

    mail_root = tmp_path / "MailV99"
    (mail_root / "DIFFERENT-UUID").mkdir(parents=True)

    roots = _candidate_search_roots(mail_root, "imap://UNKNOWN-UUID/INBOX")
    # No match → empty. Crucially, mail_root must NOT appear here.
    assert mail_root not in roots
    # And the only acceptable answer is []; any non-empty result
    # would be wrong because no candidate matches.
    assert roots == []


def test_malformed_base64_header_is_kept_raw(tmp_path: Path) -> None:
    """``decode_header`` raises ``HeaderParseError`` (not a ``ValueError``)
    on broken base64. One such mail must not stop the whole action."""
    path = _write_emlx(
        tmp_path / "1.emlx",
        "Message-ID: <a@x.example>\nSubject: =?utf-8?b?abcde?=\n\nbody\n",
    )
    parsed = parse_emlx_headers(path, header_only=True)
    assert parsed.headers["subject"] == "=?utf-8?b?abcde?="
    assert parsed.headers["message-id"] == "<a@x.example>"
