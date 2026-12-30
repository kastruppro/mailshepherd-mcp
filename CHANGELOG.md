# Changelog

All notable changes to this project are documented here. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project uses [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-30

First public version.

### Changed

- Requires FastMCP 4.1 or later (built on MCP Python SDK v2). Tool
  annotations use the SDK's snake_case fields in Python; the wire format
  sent to clients is unchanged. All other dependencies updated to their
  latest releases.
- Renamed from `apple-mail-mcp` to **mailshepherd-mcp** (package `mailshepherd_mcp`,
  command `mailshepherd-mcp`). The scope is general mailbox insight, with
  cleanup as one capability among several.
- Missing Full Disk Access no longer stops the server at startup. It
  starts, logs a warning, and every tool that needs Mail data returns an
  explanation of how to grant access. `ping` reports `mail_access`.
- Environment variables now use the `MAILSHEPHERD_MCP_` prefix. The old
  `APPLE_MAIL_MCP_` names still work as a fallback.
- The snapshot journal moved to `~/.config/mailshepherd-mcp/snapshots.db`. An
  existing `~/.config/apple-mail-mcp/snapshots.db` is used when it is the
  only one present, so earlier labels remain undoable.
- `sweep_temp_folder` responses report `newest_move_age_days` instead of
  `oldest_move_age_days` (see the cooling-period fix below).
- The server no longer prints FastMCP's startup banner, which also
  disables its PyPI update check: the server makes no network calls.

### Added

- Easier installs: a double-click bundle for Claude Desktop
  (`mailshepherd-mcp.mcpb`), a Claude Code plugin and an MCP Registry entry. The
  release workflow publishes all of them from one tag.
- A `mailbox-cleanup` skill in the Claude Code plugin. It finds the mail that
  must stay, shows a preview and waits for a yes before anything moves.
- The server tells the model to stop, and not to use AppleScript or a shell
  instead, when a tool can't move something.
- Setup texts explain how to give access to only the Mail folder instead of
  Full Disk Access on macOS 27.3 or later.
- Python 3.15 support. The development environment now uses 3.15.0;
  3.11 remains the minimum.
- Role-based permissions: `reader` (default, read-only), `organizer`
  (move and undo) and `admin` (also sweep to Trash), or a custom set via
  `MAILSHEPHERD_MCP_PERMISSIONS`. Tools without a granted permission are
  hidden from the client and re-checked at call time.
- MCP tool titles and annotations (`readOnlyHint`, `destructiveHint`,
  `idempotentHint`, `openWorldHint`) on every tool.
- `mailshepherd-mcp --version` and `--help`.
- Server instructions describing the tool workflow for the model.
- Continuous integration: format, lint and build checks, plus the test
  suite on macOS with Python 3.11 to 3.15. A tag-triggered release
  workflow runs the same checks and tests, then publishes to PyPI through
  trusted publishing.

### Fixed

- Mail that might be a receipt is no longer moved. A subject without a known
  receipt word used to count as marketing. Now a message is moved only when
  Mail also saw an unsubscribe link in it; the rest stays and is counted in
  `unclear`. If nothing can be told apart, `bulk_action` moves nothing
  (`receipts_not_separable`).
- Many more receipt words are known, such as "purchase", "ticket", "køb",
  "bestilling", "billet", "pakke" and "regning".
- `unsubscribe_and_purge` checks all of the sender's mail before it moves
  anything, not only the first `max_messages`.
- Gmail accounts are read correctly. Mail stores their messages under All
  Mail only, so every tool that looks in INBOX by default left them out
  without saying so, and replies sent from Gmail did not protect the
  sender.
- `bulk_action`, `undo` and `sweep_temp_folder` find the messages in Mail.
  They searched for a list of ids, which Mail refuses, so nothing was moved.
  Now each message is looked up by Mail's own number and checked before it
  is touched.
- When something can't be moved, the result says why, in Mail's own words
  (`errors`).
- `bulk_action` refuses to move mail in Gmail accounts
  (`gmail_not_supported`): there, a move only adds a label and leaves the mail
  in the inbox.
- On Proton accounts `bulk_action` skips the copies in All Mail and `Labels/`.
  They are the same messages again, and mail in Trash has a copy there too.
- `bulk_action` now works when Mail keeps no local copy of the messages. It
  reads the Message-ID from Mail's index and only opens the `.emlx` file
  when the index has none.
- When Mail times out, the error says how many messages were moved before
  it. `list_snapshots` calls the rest `unconfirmed` instead of `pending`
  (which it described as moved), and trying again no longer adds to the
  count.
- An account that Mail doesn't know now stops the call. Before, the review
  mailbox was created in the last account on the list.
- Scripts address Mail by its bundle id instead of its name, which has
  failed to compile on some macOS 27.3 machines.
- The server failed to start on Python 3.11: tool result types now use
  `typing_extensions.TypedDict`, which pydantic requires before 3.12.
- `sweep_temp_folder` measured the cooling period from the oldest move
  under a label; it now uses the newest, so a label that received mail
  yesterday cannot be swept today.
- The transactional guard in `bulk_action` now sees the full subject
  instead of a truncated one, so a signal word late in a long subject is
  no longer missed.
- `propose_policy` no longer proposes `unsubscribe_and_purge` for senders
  below the bulk threshold that send transactional or account mail.
- One subject rule decides what is protected. `bulk_action` used to refuse
  a purge for subjects with a bare "account", "security" or "bekræft",
  while auto-dispose moved the same mail and `propose_policy` counted it
  as marketing.
- Mail that is already in Trash is no longer moved by `bulk_action`.
- A message that `undo` or `sweep_temp_folder` could not move is no longer
  given up on: call the tool again to retry it.
- Two servers (for example one from Claude Desktop and one from Claude
  Code) can no longer change Mail at the same time. The second call waits
  up to 10 seconds, then says that Mail is busy.
- A write call no longer starts a batch that is likely to run past the
  45-second budget, and a batch is 5 messages instead of 50.
- A malformed base64 header in one message no longer stops the whole call.
- `find_recurring_charges` counts a message once when it is stored in both
  INBOX and All Mail (Proton Bridge), and looks back three years by
  default so yearly subscriptions show up.
- `analyze_sender` no longer undercounts marketing mail when one subject
  matches several categories.
- `triage_table`, `find_buried_important` and `protect_list` took several
  seconds on a 40,000-message mailbox; they now take a fraction of one.

### Removed

- `APPLE_MAIL_MCP_LIVE` as the only write switch. It still works and
  maps to the `admin` role.
- `skipped` in the `undo` result. It was always 0.

## 0.1.0 - 2026-05-16

Internal first version (never tagged or published): sender triage from the Envelope Index,
unsubscribe link extraction, four-bucket sender policy, and reversible
bulk moves with undo and a cooling-off sweep.

[0.2.0]: https://github.com/kastruppro/mailshepherd-mcp/releases/tag/v0.2.0
