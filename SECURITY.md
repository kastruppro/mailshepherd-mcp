# Security policy

mailshepherd-mcp reads your mail data and, when you allow it, moves mail. Its
security model is described in [docs/architecture.md](docs/architecture.md)
(sections "Permissions" and "Safety net").

## Supported versions

Only the latest release receives fixes.

## Reporting a vulnerability

Please do not open a public issue. Report privately through
[GitHub's private vulnerability reporting](https://github.com/kastruppro/mailshepherd-mcp/security/advisories/new).

Include the version (`mailshepherd-mcp --version`), your macOS version, and
steps to reproduce. You can expect an acknowledgement within a week.

## What counts as a vulnerability

Examples that are in scope:

- A tool reachable or effective without the permission it requires.
- Mail moved, disposed of, or made unrecoverable outside the documented
  safety net (preview, review mailbox, undo, 7-day cooling period).
- Message bodies or other mail content returned to the client where the
  documentation says only aggregates are returned.
- AppleScript or SQL injection through tool arguments or mail content
  (sender addresses, subjects, mailbox names).
- Any network request made by the server.

Prompt injection through mail content that only changes what the model
*suggests* is a known limitation of every mail-reading assistant. It is
in scope when it bypasses a server-side guard, such as the transactional
guard in `bulk_action`.
