# mailshepherd-mcp

![macOS](https://img.shields.io/badge/macOS-Apple%20Mail-blue)

<!-- mcp-name: io.github.kastruppro/mailshepherd-mcp -->

An MCP server for Apple Mail on macOS. It answers questions about your
mailbox straight from Mail's own index, so even a 40,000-message inbox
comes back as a few compact tables instead of a flood of message bodies.
When you want to act on what you found, it moves mail in safe, reversible
steps, gated by permissions you choose.

**What you can do with it**

- See who actually fills your inbox: top senders with counts, unread
  ratios and how likely each one is to be a newsletter.
- Find what matters before you touch anything: receipts, invoices,
  password resets and other low-volume mail that is easy to miss.
- Spot recurring charges and forgotten subscriptions.
- Collect unsubscribe links (including RFC 8058 one-click) per sender.
- Get a per-sender recommendation (protect, keep but auto-tidy,
  unsubscribe and purge, or leave alone) with the evidence behind it.
- Bulk-move a sender's mail into a dated review mailbox, undo it, and
  only after a cooling-off period send it to Trash.

## How it works

```
+---------------------------------------------------------------+
|  MCP tools (FastMCP)   ->  the model sees aggregates and IDs  |
+--------------------+---------------------+--------------------+
|  db/  (read)       |  emlx/  (read)      |  actions/ (write)  |
|  SQLite read-only  |  .emlx header parse |  AppleScript,      |
|  Envelope Index    |  List-Unsubscribe   |  5 mails a script  |
+--------------------+---------------------+--------------------+
```

- **Reads** go to Mail's SQLite index (`Envelope Index`) opened read-only,
  plus the headers of individual `.emlx` files when a verdict needs them.
  A full sender table over 40K messages takes well under a second.
- **Writes** go through AppleScript in batches, with a 45-second budget per
  call to stay under the usual client timeout. Long jobs return
  `partial: true` and the number remaining, and the model simply calls
  again.
- **Message bodies never cross the MCP boundary.** When a body has to be
  inspected (for example to find an unsubscribe link in the HTML), that
  happens on your Mac and only the result is returned.
- **No network access.** The server never opens a connection and never
  visits an unsubscribe link for you; it only shows you the links. (`uv`
  downloads the packages it needs when you install or update.)

More detail, including the safety invariants: [docs/architecture.md](docs/architecture.md).

## Requirements

- macOS with Apple Mail set up. Developed on a current macOS release with
  Mail data layout `V10`; the layout version is detected automatically,
  and an unexpected index schema is reported instead of guessed at.
- [uv](https://docs.astral.sh/uv/) (it provides Python 3.11+ for you)

## Install

Every way below starts read-only. The first start downloads the Python
packages it needs (about 80 MB on disk) and can take half a minute. macOS
must also let the app [read the Mail folder](#macos-permissions).

### Claude Desktop

Download
[mailshepherd-mcp.mcpb](https://github.com/kastruppro/mailshepherd-mcp/releases/latest/download/mailshepherd-mcp.mcpb),
double-click it and choose a [role](#permissions-roles).

### Claude Code

The plugin brings the server and a cleanup skill:

```
/plugin install mailshepherd --marketplace kastruppro/mailshepherd-mcp
```

Choose the role with `/plugin configure mailshepherd@mailshepherd-mcp`. The skill,
`mailbox-cleanup`, takes a cleanup in a safe order: find what must stay, show
what would move, wait for your yes, and only then move it.

To add only the server:

```bash
claude mcp add --scope user mailshepherd -e MAILSHEPHERD_MCP_ROLE=reader -- uvx mailshepherd-mcp
```

### Other MCP clients

Any client that can launch a stdio server works. Most of them take this:

```json
{
  "mcpServers": {
    "mailshepherd": {
      "command": "/Users/YOU/.local/bin/uvx",
      "args": ["mailshepherd-mcp"],
      "env": { "MAILSHEPHERD_MCP_ROLE": "reader" }
    }
  }
}
```

Use the absolute path from `which uvx`: apps started from the Dock do not
see your shell's `PATH`.

### From source

```bash
git clone https://github.com/kastruppro/mailshepherd-mcp.git
cd mailshepherd-mcp
uv run mailshepherd-mcp --version
```

Then use `uv --directory /path/to/mailshepherd-mcp run mailshepherd-mcp` as the
command.

## macOS permissions

Two separate macOS privacy permissions are involved. Both are granted to
the **app that launches the server** (Claude, Terminal, iTerm, your IDE),
not to Python.

| Permission | Needed for | How |
|---|---|---|
| **The Mail folder, or Full Disk Access** | Every read tool. Mail's data lives under `~/Library/Mail`, which macOS protects. | System Settings > Privacy & Security > Full Disk Access: add the app, then quit and relaunch it. On macOS 27.3 or later, choose only the Mail folder if you can (see below). |
| **Automation (Mail)** | Write tools only (`bulk_action`, `undo`, `sweep_temp_folder`). | macOS asks "... wants to control Mail" the first time. If you declined, enable it under System Settings > Privacy & Security > Automation. |

**Give as little access as you can.** The server reads only
`~/Library/Mail`. From macOS 27.3 an app can get access to single
protected folders instead of the whole disk:

- When macOS asks, click **Choose Folder** and pick the Mail folder. Do not
  click **Bypass System Protections**; that gives access to everything.
- If the app already has Full Disk Access, remove it from the list with
  **−**, add it again with **+**, and choose the folder when macOS asks.
- macOS offers the choice for some apps only. If yours is not one of them,
  Full Disk Access is the only way.

Apple describes the steps in
[its support article](https://support.apple.com/en-us/149699).

Without access the server still starts. Every read tool then returns an
explanation of how to grant it, and `ping` reports `mail_access` so you can
check the setup from the chat.

## Permissions (roles)

By default the server is **read-only**. The write tools are not even
listed to the model until you grant them. Choose a role in the install
dialog, or in the server's `env` block:

| Role | Permissions | Tools available |
|---|---|---|
| `reader` (default) | `read` | All analysis tools, `list_snapshots`, `ping` |
| `organizer` | `read`, `move`, `restore` | + `bulk_action`, `undo` |
| `admin` | `read`, `move`, `restore`, `dispose` | + `sweep_temp_folder` |

For finer control set `MAILSHEPHERD_MCP_PERMISSIONS` instead, for example
`read,move`. Two rules always apply: `read` is always included, and `move`
always brings `restore` with it, so anything that can be moved can also be
put back.

A typo in a role or permission name stops the server at startup with a
clear error instead of guessing. Each write tool also re-checks its
permission when called, so a hidden tool cannot be reached by name.

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `MAILSHEPHERD_MCP_ROLE` | `reader` | `reader`, `organizer` or `admin` |
| `MAILSHEPHERD_MCP_PERMISSIONS` | unset | Comma-separated permissions; overrides the role |
| `MAILSHEPHERD_MCP_SNAPSHOT_DB` | `~/.config/mailshepherd-mcp/snapshots.db` | Where bulk moves are journaled for undo |
| `MAILSHEPHERD_MCP_ROOT` | `~/Library/Mail` | Mail data root (used by the tests) |

Versions before 0.2 used the `APPLE_MAIL_MCP_` prefix. Those names still
work as a fallback, and `APPLE_MAIL_MCP_LIVE=1` maps to `admin`.

## Tools

| Tool | Permission | What it does |
|---|---|---|
| `ping` | read | Version, active permissions and whether Mail's data is readable |
| `list_accounts` | read | Mail accounts with message totals |
| `list_mailboxes` | read | Mailboxes, optionally for one account |
| `triage_table` | read | Senders grouped with counts, unread ratio and newsletter likelihood |
| `find_buried_important` | read | Low-volume senders with transactional-looking subjects |
| `protect_list` | read | Senders that must never be touched (receipts, banks, accounts, authorities) |
| `analyze_sender` | read | Deep dive on one sender: volume, cadence, subject categories, sample headers |
| `compare_addresses_by_domain` | read | Every address at one domain side by side |
| `find_recurring_charges` | read | Regular receipt/invoice streams, such as forgotten subscriptions |
| `extract_unsubscribe_links` | read | `List-Unsubscribe` URLs, mailto and one-click POST targets |
| `propose_policy` | read | One of four verdicts for a sender, with evidence |
| `list_snapshots` | read | Recent bulk-move labels with counts and status |
| `bulk_action` | move | Preview (default) or apply a verdict for one sender |
| `undo` | restore | Move everything under a label back where it came from |
| `sweep_temp_folder` | dispose | Send a label's review mailbox to Trash after the cooling period |

Every tool carries MCP annotations (`readOnlyHint`, `destructiveHint`,
`idempotentHint`), so clients that ask for confirmation on destructive
tools do so automatically.

## The safety model

Nothing is deleted in the same step as it is moved.

1. `bulk_action` previews by default. Only `apply=True` changes anything,
   and the model is instructed to show you the preview and wait for your
   confirmation first.
2. Applying moves the mail into a dated `MCP-Trashed-YYYY-MM-DD` mailbox
   in the **same account** and journals every message in a local SQLite
   file before and during the move.
3. You review that mailbox in Mail. `undo(label)` restores everything,
   even after a partial or interrupted run.
4. `sweep_temp_folder(label)` sends the label to the account's Trash, but
   only when the newest move under that label is at least 7 days old. The
   7-day minimum cannot be lowered by the caller. Mail's Trash still
   holds the messages until Mail empties it.
5. Mail that looks transactional (invoices, receipts, password resets,
   account and government mail) is refused for `unsubscribe_and_purge`
   on the server, regardless of what the model decided.
6. Mail that might be a receipt stays. The server knows many receipt words
   in English and Danish, but not all, so it moves a message only when Mail
   also saw an unsubscribe link in it. If a sender's receipts can't be told
   from its newsletters that way, its mail is left where it is, and the
   result says how many (`unclear`).

**Gmail accounts are read-only for now.** Every read tool covers them, but
`bulk_action` refuses to move their mail. In a Gmail account Mail only adds a
label, so the mail would stay in the inbox.

**Replies are recognised only in an English or Danish Sent mailbox.** A sender
you have replied to is protected, but with Mail in another language the
server may not find your Sent mailbox, and `reply_count` is then 0. Look
extra closely at the preview.

## Development

```bash
uv sync
uv run pytest                  # fixtures only; no Full Disk Access needed
uv run ruff format src tests
uv run ruff check src tests
uv run python scripts/probe_mail_version.py   # diagnose your Mail data layout
```

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports:
[SECURITY.md](SECURITY.md).

## Credits

Pattern constants ported under MIT from
[patrickfreyer/apple-mail-mcp](https://github.com/patrickfreyer/apple-mail-mcp)
and AppleScript verb details from
[sweetrb/apple-mail-mcp](https://github.com/sweetrb/apple-mail-mcp).
The Envelope Index query approach was informed by
[like-a-freedom/rusty_apple_mail_mcp](https://github.com/like-a-freedom/rusty_apple_mail_mcp)
and the `.emlx` disk walk by
[imdinu/apple-mail-mcp](https://github.com/imdinu/apple-mail-mcp); no code
was copied from either.

## License

MIT. See [LICENSE](LICENSE).
