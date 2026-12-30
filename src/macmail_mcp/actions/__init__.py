"""Write-layer modules: AppleScript shell-out, snapshots, bulk dispatch.

Anything that mutates Mail.app state lives here. Reads belong in
``db/`` (Envelope Index SQLite) or ``emlx/`` (on-disk MIME); this
package is the only place that calls ``osascript``.

Two hard invariants enforced by the modules below:

1. **Dry-run by default.** Every public entry point through
   :mod:`bulk` defaults to ``apply=False`` and never spawns a
   subprocess in that mode.
2. **Move != dispose.** Bulk actions move into a dated
   ``MCP-Trashed-YYYY-MM-DD`` mailbox; the snapshot DB records the
   original location; disposal-to-Trash only happens in a separate
   :func:`tools.actions.sweep_temp_folder` call after a cooling
   period (and even then ``delete`` moves to Trash, not erase - Mail
   empties Trash per its own policy). The user always has time to
   review in Mail.app.
"""
