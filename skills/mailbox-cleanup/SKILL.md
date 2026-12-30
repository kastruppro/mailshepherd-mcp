---
name: mailbox-cleanup
description: Use when the user wants to clean up, tidy or declutter Apple Mail, get rid of newsletters, junk or bulk mail, move or remove mail from certain senders, unsubscribe, or undo or finish an earlier cleanup.
---

# Mailbox cleanup

Find out what must stay before you move anything, and let the user decide.
Do all of it with the mailshepherd tools.

## Steps

1. **Check.** Call `ping`. If `mail_access` is not `ok`, show the user its text
   and stop. If there is no `bulk_action` tool, the server is read-only: do
   steps 2 and 3, and say that moving mail needs the role `organizer`.
2. **Protect.** Call `protect_list` and `find_buried_important`. Both: the second
   finds receipts and account mail from rare senders. Never use
   `unsubscribe_and_purge` on a sender from either list.
3. **Choose.** Call `triage_table`, then `propose_policy` for each sender worth
   cleaning. Call `extract_unsubscribe_links` now, before the mail moves.
4. **Preview.** Call `bulk_action` without `apply` for each sender. Set
   `max_messages` to the sender's total, because the default stops at 200.
   For `multiple_source_accounts`, preview once per `source_account`, each with
   its own `label`: `MCP-Trashed-YYYY-MM-DD-A`, then `-B`.
5. **Ask.** Show sender, account, number of messages and what happens to them,
   and what you leave alone. Then wait for a yes. If the user already named the
   senders and told you to move them, that is the yes, for those senders only.
6. **Move.** Repeat the approved previews with `apply=True`, one at a time. While
   a result has `partial: true`, make the same call again.
7. **Report**, with all four parts:
   - **Moved:** number of messages and label, per sender.
   - **Undo:** `undo` with that label puts everything back.
   - **Trash:** nothing is deleted. After 7 days `sweep_temp_folder` can send
     the label to Trash, if the user asks for it.
   - **Unsubscribe:** the links, for the user to open. Until then new mail
     keeps coming.

## When a tool refuses or fails

| Result | What to do |
|---|---|
| `sender_is_protected` | Preview `keep_subscribed_auto_dispose`, which skips receipts, or leave the sender alone. |
| `no_resolvable_message_ids` | Stop for this sender. The user can sort Mail by sender and move the mail by hand. |
| Timeout, or Mail is busy | Try once more. Then ask the user to quit and reopen Mail. |

Never use `osascript`, the shell or Mail's own files instead. The tools skip
receipts and write down every move so that it can be undone; a script does
neither.
