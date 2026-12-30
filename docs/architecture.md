# Architecture

This document explains how mailshepherd-mcp is put together and which
invariants the code relies on. Comments in the source refer back to the
numbered sections here.

## Design principle

Heavy lifting stays on the Mac. The model only ever sees aggregated rows,
samples, counts and URLs, never message bodies. If a body has to be
inspected (for example to find an unsubscribe link in the HTML), the
server does it locally and returns a verdict or a URL.

The target is a full triage of a 40,000-message inbox in roughly 20,000
tokens of model context.

## Three layers

| Layer | Package | Purpose | Cost |
|---|---|---|---|
| Read (bulk) | `db/` | SQLite, read-only, on Mail's `Envelope Index`; sender aggregates in one SQL pass | 0.1 to 0.4 s on 40K messages |
| Read (headers) | `emlx/` | Parse `.emlx` files for `List-Unsubscribe`, `List-ID`, `Precedence`, HTML unsubscribe fallback; Message-ID when the index has none | about 3 ms per file |
| Write | `actions/` | `osascript` shell-out, 5 messages per script, about 45 s per tool call | about 0.2 s per message on iCloud, 0.7 to 0.9 s on Proton (6 s seen once) |

Supporting modules:

- `config.py` finds the Mail data directory (`~/Library/Mail/V*`, highest
  version wins) and raises `FullDiskAccessError` when macOS blocks it.
- `mailbox_url.py` is the only parser for Mail's `imap://` and `local:///`
  mailbox URLs. Do not hand-roll URL parsing elsewhere.
- `classify/` holds the sender and subject patterns and the pure
  `decide_policy()` function.
- `permissions.py` resolves the role or permission set (see below).
- `tools/` contains the MCP tool wrappers, one module per domain. Each
  module exposes `register(server)`.

## Mail data layout

Mail's data directory version changes across macOS releases (`V8`, `V9`,
`V10`, ...). Code never hardcodes a version: it goes through
`config.find_mail_dir()`. The Envelope Index columns used here have been
stable, but `db.envelope.probe_schema()` checks them and raises
`EnvelopeSchemaError` when something is missing, so a changed layout is
reported instead of producing wrong answers.

**Gmail.** Mail stores a Gmail message once, under `[Gmail]/All Mail`. That
it is also in the inbox, in Sent or under a label is a row in the table
`labels (message_id, mailbox_id)`. A mailbox filter and the check for sent
mail therefore match a message by its own mailbox or by a label
(`db.queries._in_mailbox_sql`). The table is optional: without it only the
message's own mailbox counts.

## Missing access to Mail's data

Reading `~/Library/Mail` requires Full Disk Access for the app that
launches the server. From macOS 27.3 access to just that folder is enough
where macOS offers it. The server reads nothing else that is protected. It
starts without access, logs a warning, and:

- every tool that touches Mail data returns a tool error explaining how
  to grant access (`server.MailAccessMiddleware`);
- `ping` reports `mail_access` with the same explanation.

It never degrades to empty results: an empty triage table would mislead
the model into concluding the mailbox is clean.

## Permissions

The server runs locally for one user, so roles are capability profiles
the user picks for the model, not accounts.

| Permission | Grants |
|---|---|
| `read` | All read tools. Always granted. |
| `move` | `bulk_action(apply=True)`. Implies `restore`. |
| `restore` | `undo` |
| `dispose` | `sweep_temp_folder` |

Roles: `reader` = read; `organizer` = read, move, restore; `admin` = all.
Configuration order: `MAILSHEPHERD_MCP_PERMISSIONS`, then `MAILSHEPHERD_MCP_ROLE`,
then the legacy `APPLE_MAIL_MCP_LIVE=1` (maps to admin), then `reader`.
Unknown names fail at startup.

Three layers enforce it:

1. **Visibility.** Every tool carries exactly one permission tag; tools
   whose permission is missing are disabled before the server starts, so
   they never appear in the tool list.
2. **Call-time check.** Each write tool calls `permissions.require()`
   before doing anything.
3. **Subprocess gate.** `actions.applescript.run_osascript` refuses to
   spawn `osascript` unless the grant includes a write permission.

## Safety net

`bulk_action` never disposes of mail in the same call as it moves it.

1. **Move first.** Applying a verdict moves the sender's messages into a
   dated `MCP-Trashed-YYYY-MM-DD` mailbox via AppleScript.
2. **Journal.** Each message is recorded as
   `(message_id, original_mailbox, timestamp, label)` in
   `~/.config/mailshepherd-mcp/snapshots.db`. Installs that only have the
   pre-0.2 `~/.config/apple-mail-mcp/snapshots.db` keep using it, so old
   labels stay undoable.
3. **Review and undo.** The user reviews the mailbox in Mail;
   `undo(label)` moves everything back.
4. **Cooling period.** `sweep_temp_folder(label)` sends the label to the
   account's Trash only when the newest move under the label is at least
   `cooling_days` old. `cooling_days` is clamped to a minimum of 7; a
   caller passing 0 cannot lower it. AppleScript's `delete` moves to
   Trash; it does not erase. Messages stay recoverable until Mail empties
   Trash.
5. **Transactional guard.** `bulk_action` refuses `unsubscribe_and_purge`
   (reason `sender_is_protected`) when any candidate's full subject is in
   the `transactional`, `account` or `official` category. That rule is
   `classify.patterns.is_protected_subject()`; `find_buried_important`
   uses it too, and `keep_subscribed_auto_dispose` skips the same
   subjects. A wrong verdict from the
   model therefore cannot bypass the policy layer. Dry runs still report
   candidate counts. `decide_policy()` itself never proposes a purge for
   a sender with transactional or account subjects.
   No word list knows every receipt, so an unknown subject is never taken
   for a newsletter. A message is moved only when Mail also saw an
   unsubscribe link in it (`messages.unsubscribe_type > 0`); in one real
   mailbox of 43,798 messages 4 % of the clear receipts had one.
   `keep_subscribed_auto_dispose` leaves the rest and counts them in
   `unclear`. `unsubscribe_and_purge` is refused (reason
   `receipts_not_separable`) if one message is unclear. Both look at all of
   the sender's mail in scope, not only the first `max_messages`.
   Mail in a Trash mailbox is never a candidate.
   A script written by the model would skip this rule and the journal, so
   the server instructions tell it to stop when a tool can't move
   something.
6. **Per-chunk journaling.** Snapshot rows are written before the move
   and marked per chunk as AppleScript confirms them. A row that stays
   `pending` is unconfirmed (and shown as `unconfirmed` by
   `list_snapshots`): Mail failed or timed out, and the mail may or may not
   have moved. A new try replaces it. An error in a late
   chunk leaves the earlier chunks recorded, so `undo` restores them. A
   message that `undo` or `sweep_temp_folder` could not move keeps its
   status and gets a `reason`, so the next call tries it again. The result
   carries the reason too: up to three of Mail's own error texts in `errors`.
7. **One account per call.** `bulk_action` works on exactly one source
   account per call and refuses with `multiple_source_accounts` (and
   per-account counts) otherwise. The review mailbox is always created in
   the same account as the source: cross-store moves fail silently in
   AppleScript. When running several per-account `bulk_action`s on the
   same day, pass a distinct `label=` to each; otherwise `undo` and
   `sweep_temp_folder` refuse the mixed label.
8. **Folder namespaces.** Some IMAP servers (for example Proton Mail
   Bridge) silently ignore a top-level mailbox create. The server
   verifies the mailbox after creating it, falls back to the account's
   `Folders/` namespace, and records the resolved path. Moves, journal
   rows, undo and sweep all use that resolved path; the label stays the
   plain `MCP-Trashed-YYYY-MM-DD`.
9. **No moves in Gmail.** `bulk_action` refuses mail in Gmail's own folders
   (reason `gmail_not_supported`), previews included. Mail answers that the
   move went well, but it only adds a label: the mail stays in the inbox, and
   moving it back leaves the new label on. A move to All Mail takes both
   labels off. Tested with one message on a real account (macOS 27.3.1),
   from INBOX and from All Mail.
10. **Proton's extra copies are never a source.** Proton Mail Bridge shows
   every message in `All Mail`, also mail in Trash, and once more in
   `Labels/<name>` for each label. A message leaves its folder only when the
   copy in that folder moves, so candidates in those mailboxes are skipped in
   an account that has a top-level `All Mail`
   (`db.queries._proton_views`).

## Concurrency and the snapshot database

- `snapshots.db` runs in WAL mode with `busy_timeout=5000` and
  `synchronous=NORMAL`, so reading snapshots during a bulk move is safe.
- The three write tools are `async`, run their blocking work in a thread
  (`asyncio.to_thread`) and hold one lock (`actions/_lock.py`) around the
  whole read-journal, AppleScript, write-journal sequence. Mail's
  AppleScript interface therefore never sees parallel moves or deletes.
  The lock has two parts: a thread lock, and an `flock` on
  `~/.config/mailshepherd-mcp/mail.lock` that also covers other server
  processes (each MCP client starts its own). A call waits up to 10
  seconds and then fails with a clear message, before anything is changed.
  `run_osascript` takes the same lock again per chunk on the same thread,
  so it must stay reentrant. Previews don't take it.
- A message is looked up by Mail's own number, which is `messages.ROWID` in
  the index: `«class mssg» id 123 of mailbox "INBOX"` (the plain words
  `message id 123` do not compile, because Mail also has a property with that
  name). It takes 0.2 seconds in a mailbox of any size. Never search with
  `whose`: Mail refuses `whose message id is in {...}` (error -1700), and a
  search for one id gave no answer in 45 seconds on 24,000 messages.
- The script compares the Message-ID with the expected one before it moves or
  deletes, because the index can be behind. A message that doesn't match is
  reported and left alone.
- The number is not kept in the journal, because a message can get a new one
  when it moves. `undo` and `sweep_temp_folder` read the review mailbox from
  the index and find each journaled message by its Message-ID. Mail in there
  without a journal row is not touched.
- The Message-ID comes from the index
  (`message_global_data.message_id_header`). The server opens the `.emlx`
  file only when the index has no usable value, because Mail often keeps no
  local copy. The column is optional: `probe_schema` does not require it.
- One script does all three jobs (`applescript.render_script`). It answers
  with a count and one line per failure, by number. If the answer doesn't
  account for every message, the call fails and the rows stay unconfirmed.
- A target without a destination goes to Trash. The renderer only accepts
  that out of a `MCP-Trashed-...` mailbox.
- Mail is addressed by its bundle id (`tell application id
  "com.apple.mail"`). The name form has failed to compile on some macOS
  27.3 machines.
- Mailboxes are addressed by path (`mailbox "A/B"`), which works for
  local nested, slash-named and IMAP nested mailboxes alike.
- The schema is version 2 (per-account destination). Version 1 databases
  are migrated in place on open, preserving rows.

## Token budget

- `triage_table` returns at most 200 sender rows from one SQL pass, with
  the newsletter likelihood computed on the server.
- `bulk_action` returns counts only. `max_messages` defaults to 200;
  zero or negative values are clamped to that cap.
- A write call has a budget of 45 seconds. A new chunk of 5 messages
  starts only if one as slow as the last would still fit, so a call
  normally returns before a 60-second client timeout. The first chunk
  always runs, and one chunk is stopped after 120 seconds. A partial result carries `partial: true` and `remaining`, so
  the model calls again. If the client gives up first, the journal is
  still correct: call `list_snapshots` to see what was moved.
- `bulk_action` is two-phase: `apply=False` (the default) previews; only
  after the user confirms does the model call it with `apply=True`.

## Testing

All tests run against fixtures: a synthetic Envelope Index and `.emlx`
files built in `tests/conftest.py`. `run_osascript` is always replaced, for
most tests by `tests/fake_mail.py`: it reads the script, moves the messages in
the fixture index and refuses what the real Mail refuses. Golden AppleScript
snapshots in `tests/golden_scripts/` pin the rendered scripts. No test needs
Full Disk Access or touches the real Mail.

Behaviour against the real Mail app is verified by hand. Any manual check
must be reversible: create a test mailbox, move into it, read back,
restore. Never treat a real inbox as disposable.
