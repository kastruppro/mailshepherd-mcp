"""Render and execute AppleScript snippets against Mail.app via ``osascript``.

This is the only module in the codebase that spawns a subprocess to
mutate Mail.app state. It's intentionally minimal: no Mail-domain
logic beyond rendering the two scripts we need (create the review mailbox;
move or delete messages) and reading Mail's answer.

Write gate
----------

At least one write permission (``move``/``restore``/``dispose``, see
:mod:`mailshepherd_mcp.permissions`) must be granted for any subprocess call
to fire. With the default ``reader`` role, ``run_osascript`` raises
:class:`AppleScriptError` immediately: the safety floor that lets unit
tests run without ever risking the user's real mailbox. The tools check
their specific permission earlier still; this is the last line of
defence.

Identifying messages
--------------------

A message is looked up by Mail's own number, ``message id 123 of mailbox
"INBOX"``. That is ``messages.ROWID`` in the index, and it takes 0.2 seconds
in a mailbox of any size. A search does not work: Mail refuses
``whose message id is in {...}`` (error -1700), and a search for one id gave
no answer in 45 seconds on 24,000 messages (all measured on macOS 27.3.1).

A message can get a new number when it moves, and the index can be a moment
behind. So the script compares the message's RFC 5322 ``Message-ID`` with the
one we expect before it does anything. That id is also what the journal keeps.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import groupby
from typing import NamedTuple

from .. import permissions
from ._lock import MUTATION_LOCK
from .snapshot import is_valid_label

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 120
"""Max wall time for one ``osascript`` invocation. Mail.app's ``move``
on a slow IMAP account routinely takes 30-60s; we leave generous
headroom but cap it so a hung Mail.app process can't wedge the MCP."""

BATCH_SIZE = 5
"""Messages per script. The time budget is only checked between scripts, and
a message on a Proton account usually takes under a second but once took 5.8,
so this keeps a script at about 30 seconds in the worst case seen. A new script costs only a few tenths of a second."""

MAX_ERROR_TEXTS = 3
"""Different error texts passed on to the model. They mostly repeat."""


class Place(NamedTuple):
    """A mailbox in an account. ``account`` is ``""`` for "On My Mac"."""

    account: str
    mailbox: str


class Target(NamedTuple):
    """One message, where it is and where it must go."""

    rowid: int
    """Mail's own number for it, the same as ``messages.ROWID``."""
    message_id: str
    source: Place
    dest: Place | None
    """``None`` means Trash. Only allowed out of a review mailbox."""


class AppleScriptError(RuntimeError):
    """``osascript`` failed, was disabled, or returned a parse error."""


class AppleScriptTimeout(AppleScriptError):
    """``osascript`` exceeded ``TIMEOUT_SECONDS``."""


@dataclass(frozen=True)
class BatchResult:
    """What happened to the messages handed to Mail, over one or more scripts."""

    moved: int = 0
    attempted: int = 0
    errors: dict[Target, str] = field(default_factory=dict)
    """Every message Mail did not move, with Mail's own error text."""

    @property
    def failed(self) -> int:
        return len(self.errors)

    def merge(self, other: BatchResult) -> BatchResult:
        return BatchResult(
            moved=self.moved + other.moved,
            attempted=self.attempted + other.attempted,
            errors={**self.errors, **other.errors},
        )


def sample_errors(texts: Iterable[str]) -> list[str]:
    """The first few different error texts."""
    return list(dict.fromkeys(texts))[:MAX_ERROR_TEXTS]


def writes_enabled() -> bool:
    """``True`` iff the resolved grant includes any write permission."""
    return permissions.resolve().can_write


# ---------------------------------------------------------------------------
# Subprocess wrapper
# ---------------------------------------------------------------------------


def run_osascript(script: str, *, timeout: int = TIMEOUT_SECONDS) -> str:
    """Run ``script`` through ``osascript`` and return stdout.

    Refuses to fire unless a write permission is granted (see
    :func:`writes_enabled`).
    Tests should mock this function rather than rely on the env-var
    gate alone - the gate is a fallback, not the primary safety net.

    Raises:
        AppleScriptError: no write permission OR ``osascript`` exited
            non-zero OR returned a stderr starting with ``execution
            error:`` (the Mail.app refusal pattern).
        AppleScriptTimeout: the call exceeded ``timeout``.
    """
    if not writes_enabled():
        raise AppleScriptError(
            "dry-run: subprocess disabled (no write permission; set "
            "MAILSHEPHERD_MCP_ROLE=organizer or admin to enable)"
        )

    # Every osascript call passes through here, whoever the caller is, so
    # this is where Mail is protected against parallel scripts. The lock is
    # reentrant: a tool that holds it for a whole operation gets through.
    with MUTATION_LOCK:
        try:
            proc = subprocess.run(  # noqa: S603 - script is built internally
                ["/usr/bin/osascript", "-"],
                input=script,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise AppleScriptTimeout(f"osascript timed out after {timeout}s") from e

    if proc.returncode != 0:
        tail = (proc.stderr or "").strip()[-500:]
        raise AppleScriptError(f"osascript failed (exit {proc.returncode}): {tail}")
    # The docstring's second guard: a Mail.app refusal that reaches
    # stderr on exit 0. Rare, but returning stdout as-is here would
    # let a garbled-but-well-formed count line pass reconciliation.
    # Review 2026-07-07 - the check was documented but
    # never implemented.
    stderr_head = (proc.stderr or "").lstrip()
    if stderr_head.startswith("execution error:"):
        raise AppleScriptError(f"osascript execution error: {stderr_head[:500]}")
    return proc.stdout


# ---------------------------------------------------------------------------
# Script rendering
# ---------------------------------------------------------------------------


def _render_account_lookup_block(uuid: str, varname: str, *, indent: str = "  ") -> str:
    """Render an AppleScript block that binds ``<varname>`` to the
    Mail.app account whose ``id`` matches ``uuid``.

    Mail.app's ``account "<name>"`` accessor looks up by DISPLAY NAME
    (user-editable). The Envelope-Index netloc, by contrast, is the
    stable account UUID. We MUST address accounts by ``id of acct``
    not by name - otherwise a user-renamed account breaks every
    bulk_action / undo / sweep.

    The ``id`` Apple returns sometimes carries an ``@host`` suffix
    (``UUID@imap.example.com``). We accept both shapes by comparing
    the full netloc and the leading UUID-only portion.

    Args:
        uuid: The account UUID (possibly with ``@host`` suffix) from
            the Envelope-Index mailbox URL.
        varname: AppleScript variable name to bind (e.g. ``"srcAcct"``,
            ``"destAcct"``). Never ``"acct"``: that is the loop variable,
            and it keeps the last account after the loop, so an unknown
            account would pass the check below.
        indent: Indentation prefix for each line. Default is two spaces
            (top-level ``tell application id "com.apple.mail"`` block). Pass
            ``"    "`` (four spaces) when nesting inside a ``try``
            block.

    Returns:
        A code block ending with ``set <varname> to acct`` and
        erroring if no match is found. Does NOT include a trailing
        newline after the error line - callers add the next line.
    """
    uuid_q = _quote(uuid)
    uuid_only = uuid.split("@", 1)[0]
    if uuid_only == uuid:
        cmp_expr = f"acctId is {uuid_q}"
    else:
        cmp_expr = f"acctId is {uuid_q} or acctId is {_quote(uuid_only)}"
    return (
        f"{indent}set {varname} to missing value\n"
        f"{indent}repeat with acct in accounts\n"
        f"{indent}  set acctId to (id of acct as string)\n"
        f"{indent}  if {cmp_expr} then\n"
        f"{indent}    set {varname} to acct\n"
        f"{indent}    exit repeat\n"
        f"{indent}  end if\n"
        f"{indent}end repeat\n"
        f'{indent}if {varname} is missing value then error "account not found: " & {uuid_q}'
    )


def _quote(value: str) -> str:
    """Escape ``value`` for an AppleScript double-quoted string.

    Rejects any control character (CR/LF/TAB/NUL/…). Such characters
    in a mailbox name or message-id would inject newlines into the
    rendered AppleScript and produce a parse error - Mail.app's
    response to which is occasionally a hang.
    Callers should percent-decode + sanitise URLs before quoting.
    """
    if any(c < " " or c == "\x7f" for c in value):
        raise ValueError(f"_quote: refuses control character in value {value!r}")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


FOLDER_NAMESPACE = "Folders"
"""IMAP folder-namespace container some providers expose in Mail.app.

Proton Bridge is the known case: user folders live under a ``Folders``
container mailbox (labels under ``Labels``), and an IMAP ``CREATE`` of a
top-level mailbox is refused - SILENTLY from AppleScript's point of
view: ``make new mailbox ... at acct`` returns without error and the
mailbox simply never exists (verified live 2026-07-07). Creation of
per-account review mailboxes therefore falls back to
``Folders/<name>`` when the top-level shape doesn't materialise. The
path-form accessor (``mailbox "Folders/X" of acct``) resolves the
nested mailbox directly - see the mailbox-addressing notes on
:func:`_mailbox_path_expr`."""


def render_ensure_mailbox_script(name: str, account: str | None = None) -> str:
    """Script that creates ``name`` if missing and RETURNS the resolved path.

    Account-scoped when ``account`` is given (the mailbox is created
    inside that account); otherwise created at the top level so it
    shows up under "On My Mac". The script is idempotent - repeated
    runs are a no-op.

    The account-scoped variant verifies the mailbox actually exists
    after creation. Some IMAP backends (Proton Bridge) silently refuse
    top-level creates; the script then retries under
    :data:`FOLDER_NAMESPACE` (``Folders/<name>``) and errors loudly if
    BOTH shapes fail - a silent no-op here would send every subsequent
    move into a nonexistent destination. The script's return value is
    the mailbox path that actually exists, which
    :func:`ensure_mailbox_exists` hands back to the caller.

    The account is resolved by UUID via :func:`_render_account_lookup_block`
    so a user-renamed account doesn't break creation (per-account
    dest design). Mail.app's ``account "<name>"`` accessor looks up by
    display name (user-editable) - we MUST walk by ``id of acct as string``.
    """
    name_q = _quote(name)
    if account:
        acct_block = _render_account_lookup_block(account, "mailAcct")
        ns_q = _quote(f"{FOLDER_NAMESPACE}/{name}")
        return (
            'tell application id "com.apple.mail"\n'
            f"{acct_block}\n"
            f"  if (exists mailbox {name_q} of mailAcct) then return {name_q}\n"
            f"  if (exists mailbox {ns_q} of mailAcct) then return {ns_q}\n"
            "  try\n"
            f"    make new mailbox with properties {{name:{name_q}}} at mailAcct\n"
            "  end try\n"
            "  delay 2\n"
            f"  if (exists mailbox {name_q} of mailAcct) then return {name_q}\n"
            "  try\n"
            f"    make new mailbox with properties {{name:{ns_q}}} at mailAcct\n"
            "  end try\n"
            "  delay 2\n"
            f"  if (exists mailbox {ns_q} of mailAcct) then return {ns_q}\n"
            f'  error "cannot create mailbox " & {name_q} & '
            f'" in account: top-level and " & {ns_q} & " both failed"\n'
            "end tell\n"
        )
    return (
        'tell application id "com.apple.mail"\n'
        f"  if not (exists mailbox {name_q}) then\n"
        f"    make new mailbox with properties {{name:{name_q}}}\n"
        "  end if\n"
        f"  return {name_q}\n"
        "end tell\n"
    )


def _mailbox_path_expr(mailbox_name: str, container_expr: str = "") -> str:
    """Render a possibly-nested mailbox path as an AppleScript PATH-form
    reference.

    ``mailbox_name="Work/Projects"`` + ``container_expr="srcAcct"`` →
    ``mailbox "Work/Projects" of srcAcct``. Mail.app's canonical
    AppleScript mailbox ``name`` IS the full slash-separated path, so
    the path form addresses every shape with one expression:

    * genuinely nested mailboxes (``Work`` > ``Projects``),
    * mailboxes whose display name contains a LITERAL ``/`` (creatable
      via rename in Mail.app; Mail itself conflates them with nesting
      in ``.mboxCache.plist`` and on disk, so the path form matches
      Mail's own model 1:1),
    * flat names (trivially).

    The previous right-to-left containment chain
    (``mailbox "Projects" of mailbox "Work"``) could NOT address
    slash-named mailboxes - every message in one was charged as
    ``failed`` ("mailbox not found"). Verified live 2026-07-07 against
    Mail V10: path form resolves + enumerates on local nested, local
    slash-named, and IMAP nested mailboxes with timing equal to the
    chain form (0.18-0.27 s vs 0.16-0.53 s) - refuting the
    earlier "failed or slow fallback" claim that motivated the chain.

    Empty segments are dropped (leading/trailing/double slashes) so
    the emitted name is normalised.

    Args:
        mailbox_name: Slash-separated mailbox path (e.g. ``"INBOX"`` or
            ``"Work/Projects/Q1"``).
        container_expr: Optional outer expression to scope the lookup
            (e.g. ``"srcAcct"`` or ``""`` for top-level / "On My Mac").

    Returns:
        The rendered AppleScript expression. For ``"Work/Projects"``
        with no container: ``mailbox "Work/Projects"``.

    Raises:
        ValueError: ``mailbox_name`` has no non-empty segments.
    """
    segments = [s for s in mailbox_name.split("/") if s]
    if not segments:
        raise ValueError("_mailbox_path_expr: empty mailbox_name")
    expr = f"mailbox {_quote('/'.join(segments))}"
    if container_expr:
        expr = f"{expr} of {container_expr}"
    return expr


def _render_mailbox_decl(place: Place, prefix: str) -> str:
    """AppleScript that binds ``<prefix>Mbox`` to ``place``.

    The account is matched by UUID, not by the display name, which the user
    can change. Without an account the mailbox is top level / "On My Mac".
    """
    indent = "    "
    if not place.account:
        return f"{indent}set {prefix}Mbox to {_mailbox_path_expr(place.mailbox)}"
    account = _render_account_lookup_block(
        place.account, f"{prefix}Acct", indent=indent
    )
    mailbox = _mailbox_path_expr(place.mailbox, f"{prefix}Acct")
    return f"{account}\n{indent}set {prefix}Mbox to {mailbox}"


def _route(target: Target) -> tuple[Place, Place]:
    """Sort key: messages that go the same way next to each other."""
    return (target.source, target.dest or Place("", ""))


def render_script(targets: list[Target]) -> str:
    """Render the script that moves every target to its destination.

    A target without a destination gets Mail's ``delete``, which moves it to
    the account's Trash and does not erase it. That is only allowed out of a
    review mailbox (``MCP-Trashed-...``); anything else raises ``ValueError``.

    Targets are grouped by source and destination, so each mailbox is resolved
    once per group. An error in one message is noted and the rest goes on. If a
    mailbox can't be resolved, nothing in its group was touched, and every
    message in it gets that error.

    The script answers ``<moved>|<failed>`` and one line per failure,
    ``FAIL:<number><tab><error text>``. See :func:`_parse_result`.
    """
    blocks = []
    for (source, _), group in groupby(sorted(targets, key=_route), key=_route):
        same_way = list(group)
        dest = same_way[0].dest
        if dest is None:
            if not is_valid_label(source.mailbox.rsplit("/", 1)[-1]):
                raise ValueError(f"{source.mailbox!r} is not a review mailbox")
            dest_decl, act = "", "delete msg"
        else:
            dest_decl = _render_mailbox_decl(dest, "dest") + "\n"
            act = "move msg to destMbox"
        wanted = ", ".join(f"{{{t.rowid}, {_quote(t.message_id)}}}" for t in same_way)
        blocks.append(f"""\
  set wanted to {{{wanted}}}
  try
{_render_mailbox_decl(source, "src")}
{dest_decl}\
    repeat with i from 1 to count of wanted
      set {{msgNo, msgId}} to item i of wanted
      try
        set msg to «class mssg» id msgNo of srcMbox
        if (message id of msg) is not msgId then error "the number now belongs to another message"
        {act}
        set movedCount to movedCount + 1
      on error errMsg
        set failedCount to failedCount + 1
        set failLines to failLines & "FAIL:" & msgNo & tab & errMsg & linefeed
      end try
    end repeat
  on error errMsg
    repeat with i from 1 to count of wanted
      set failedCount to failedCount + 1
      set failLines to failLines & "FAIL:" & (item 1 of item i of wanted) & tab & errMsg & linefeed
    end repeat
  end try
""")
    return f"""\
tell application id "com.apple.mail"
  set movedCount to 0
  set failedCount to 0
  set failLines to ""
{"".join(blocks)}\
  return (movedCount as text) & "|" & (failedCount as text) & linefeed & failLines
end tell
"""


# ---------------------------------------------------------------------------
# High-level executors
# ---------------------------------------------------------------------------


def _parse_result(stdout: str, chunk: list[Target]) -> BatchResult:
    """Read the answer from :func:`render_script`.

    Raises :class:`AppleScriptError` unless every message in ``chunk`` is
    accounted for. The journal marks a message as moved when it isn't listed
    as failed, so an answer that leaves one out must not be believed.
    """
    head, _, tail = (stdout or "").partition("\n")
    by_rowid = {str(t.rowid): t for t in chunk}
    errors: dict[Target, str] = {}
    for line in tail.splitlines():
        rowid, tab, text = line.removeprefix("FAIL:").partition("\t")
        if line.startswith("FAIL:") and tab and rowid in by_rowid:
            errors[by_rowid[rowid]] = text.strip()[:300]
    moved = len(chunk) - len(errors)
    if head.strip() != f"{moved}|{len(errors)}":
        raise AppleScriptError(
            f"Mail's answer doesn't add up: {head[:80]!r} for {len(chunk)} "
            f"messages, {len(errors)} of them listed as failed."
        )
    return BatchResult(moved=moved, attempted=len(chunk), errors=errors)


def execute(
    targets: list[Target],
    *,
    on_chunk_start: Callable[[list[Target]], None] | None = None,
    on_chunk_complete: Callable[[list[Target], BatchResult], None] | None = None,
    wall_budget_seconds: float | None = None,
) -> BatchResult:
    """Move every target to its destination, ``BATCH_SIZE`` per script.

    ``on_chunk_start`` fires BEFORE the script. ``bulk_action`` writes its
    ``pending`` journal rows there, so a message can never be moved without
    a row that ``undo`` can find. ``on_chunk_complete`` fires
    after it, so progress is saved even when a later chunk raises. An
    exception from either one, or from the script, stops the run and
    reaches the caller. The error from a script says how many messages were
    confirmed before it.

    ``wall_budget_seconds`` is checked between chunks, never inside one. A
    chunk starts only if there is time for one as slow as the last one. The
    first chunk always runs, or a slow account would never make progress.
    """
    targets = sorted(targets, key=_route)
    result = BatchResult()
    run_start = chunk_start = time.monotonic()
    for i in range(0, len(targets), BATCH_SIZE):
        chunk = targets[i : i + BATCH_SIZE]
        now = time.monotonic()
        last_chunk = now - chunk_start
        if (
            i > 0
            and wall_budget_seconds is not None
            and (now - run_start) + last_chunk > wall_budget_seconds
        ):
            break
        chunk_start = now
        if on_chunk_start is not None:
            on_chunk_start(chunk)
        try:
            chunk_result = _parse_result(run_osascript(render_script(chunk)), chunk)
        except AppleScriptError as e:
            # Say what is known, or the reader takes journal rows for moves.
            raise type(e)(
                f"{e} Mail confirmed {result.moved} of {len(targets)} "
                "messages in this call. Treat the others as not moved."
            ) from e
        if on_chunk_complete is not None:
            on_chunk_complete(chunk, chunk_result)
        result = result.merge(chunk_result)
    return result


def ensure_mailbox_exists(name: str, account: str | None = None) -> str:
    """Create the mailbox if missing; return the RESOLVED mailbox path.

    Usually the return value is ``name`` unchanged. For accounts whose
    IMAP backend refuses top-level creates (Proton Bridge - see
    :data:`FOLDER_NAMESPACE`), the mailbox materialises as
    ``Folders/<name>`` and THAT path is returned; callers must address
    the mailbox by the returned path, never by ``name`` blindly.
    Raises :class:`AppleScriptError` when neither shape can be created.
    """
    script = render_ensure_mailbox_script(name, account)
    resolved = run_osascript(script).strip()
    return resolved or name
