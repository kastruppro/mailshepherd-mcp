# Contributing

Thanks for helping. Bug reports, fixes and new read tools are welcome.

## Setup

```bash
git clone https://github.com/kastruppro/mailshepherd-mcp.git
cd mailshepherd-mcp
uv sync
uv run pytest
```

The test suite runs against fixtures (a synthetic Envelope Index and
`.emlx` files) with `osascript` mocked, so it needs neither Full Disk
Access nor a configured Mail account.

## Before you open a pull request

```bash
uv run ruff format src tests
uv run ruff check src tests
uv run pytest
```

CI runs the same checks, with the tests on macOS under every
supported Python version (3.11 to 3.15).

## Ground rules

Read [docs/architecture.md](docs/architecture.md) first. In short:

- **Never return message bodies** across the MCP boundary. Return
  aggregates, counts, samples of headers, or a verdict computed locally.
- **Every tool carries one permission tag** (`tags_for(Permission.X)`)
  and matching annotations from `tools/_meta.py`. Write tools also call
  `permissions.require()` before doing anything.
- **Write tools stay reversible**: move into the review mailbox, journal
  first, never dispose in the same call.
- **Tests never run real `osascript`.** Use the `mock_osascript` and
  `live_mode` fixtures in `tests/test_actions.py`.
- **No hardcoded Mail data version.** Go through `config.find_mail_dir()`.
- **Mailbox URLs** are parsed only by `mailbox_url.py`.
- Tool docstrings are the API the model reads: include Args, Returns and
  at least one Example.
- Every module starts with `from __future__ import annotations` and uses
  type hints.

If you change an AppleScript renderer, regenerate the matching file in
`tests/golden_scripts/` and explain the change in the pull request.

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/)
(`feat:`, `fix:`, `docs:`, `chore:`, ...), one line.

## Releases

The version is written in `pyproject.toml`, `manifest.json`,
`.claude-plugin/plugin.json` and `server.json`; a test fails when they
differ. Bump all four, run `uv lock`, and set the date in `CHANGELOG.md`.
Pushing the tag `vX.Y.Z` then publishes to PyPI, GitHub and the MCP
Registry.

To try the Claude Desktop bundle before a release:

```bash
git ls-files manifest.json pyproject.toml uv.lock README.md LICENSE src |
  zip -q -@ mailshepherd-mcp.mcpb
```

To try the plugin: `claude --plugin-dir .`

If you rename a tool, an argument or a `reason`, update
`skills/mailbox-cleanup/SKILL.md` too; a test checks the names.
