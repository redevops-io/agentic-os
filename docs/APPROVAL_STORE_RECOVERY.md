# Approval records that are damaged or cannot be used

Purpose: what the desktop app does when a saved approval record cannot be used, and how a person recovers.

Implementation: `agentic_os/approval_stores.py` (the checks and the diagnostic), `agentic_os/projects_entry.py` (the check runs before any
record is opened), `agentic_os/governed_writes/service.py` (`records_problem`, the check before a decision),
`agentic_os/projects/pending.py` (the pending reader's health check), `deploy/launcher/src-tauri` (the launcher shows the report).
Tests: `tests/test_approval_store_damage.py`, and `real_sidecar_with_a_damaged_approval_record_says_why_in_the_window` in the launcher.

## The records

All are in the per-user state folder `<app data>/io.redevops.agentic-apps/authority/`, where `<app data>` is
`~/Library/Application Support` on macOS, `%LOCALAPPDATA%` on Windows, and `$XDG_STATE_HOME` or `~/.local/state` on Linux.

| File | What it holds |
|---|---|
| `writes/requests.sqlite` | the changes agents asked for, and each decision |
| `writes/events.jsonl` | the approval ledger |
| `writes/events.jsonl.anchor` | the ledger's checkpoint |
| `writes/proposals.sqlite` | which agent proposed each product action |
| `replay.db` | approval tokens already used |
| `authority.db`, `authority.db.chain` | what each agent may do, what was revoked, and the checkpoint of that record |
| `authority.db.usage` | how much of each agent's authority has been used |

A database may have companion files (`-wal`, `-shm`, `-journal`). A database and its `-wal` or `-journal` file belong together.

## What the app does

**At start.** The packaged service checks every record before it opens any of them. If one is damaged, unreadable, read-only, locked, not a
file, in another format, or missing or empty although other records show it was in use, or if two records contradict each other, the service
does not start. The launcher window and the service's error output say what is wrong and where, what was not done, and what you can do.

- Nothing is approved, rejected or run. The local port serves nothing, and connected agents cannot propose anything.
- No record is repaired, replaced or deleted, and no empty record is made in place of one that should exist. A damaged database is not opened
  where it is; its content is checked on a private temporary copy.
- Starting again gives the same answer until the cause is gone.

**One case starts normally:** an unfinished last line in the ledger that the checkpoint does not cover, as a crash or a full disk during a
write leaves it. A copy of the whole ledger is kept first, as `events.jsonl.unfinished-<digest>`, because the next write removes that line.

**While running.** If a record goes missing, is replaced, cut short, emptied or made unreadable after the start, the pending state is reported
as unavailable (or as the last known list, marked out of date). Before every decision the whole ledger is also read from disk and checked, so a
change inside it that keeps its size is found then. The decision is refused before the request is claimed, and the request stays waiting. Quit
and start the app to see the full report. A disk that fills between claiming a request and writing the ledger is not covered by this check.

## What you can do

### The cause is outside the file

Permissions, a read-only attribute, another program holding the file, or a full disk. Fix it and press Start again. Nothing is lost.

### The content is damaged, or a file is gone

There is no automatic repair or salvage. A partly recovered approval record cannot be shown to be complete: a missing row could be a decision,
and the request it decided would be offered again.

1. Quit the app.
2. **Copy the whole `authority` folder somewhere safe before changing anything.** Keep that copy.
3. Choose one of the two paths below.

**Restore from your own backup.** Restore the whole `authority` folder as one set, never a single file. A backup older than your last decision
shows already decided changes as waiting again, forgets later revocations, and forgets later used approvals. The app cannot tell an older but
consistent backup from the current records. Check each connected application, and your list of agents, before approving anything.

**Start new approval records.** This is your explicit choice, and it loses, in the app:

- every change waiting for your approval (none of them will run);
- the history of what was approved and rejected;
- the memory of requests already made: an agent that retries can propose a change again, **including one you already approved**. Check the
  application before approving it.

The records in your connected applications are not touched. To do it:

1. In `authority/writes`, make a new folder, for example `damaged-<date>`.
2. **Move** (never delete) into it those of these that exist: `requests.sqlite`, `events.jsonl`, `events.jsonl.anchor`, `proposals.sqlite`,
   and any file with one of these names followed by `-wal`, `-shm` or `-journal`. Move all four, including the ones that are not damaged. If
   you move only the list or only the ledger, the other one shows it is missing and the app refuses to start. Leave `apps.sqlite` (your
   installed applications) and `corrections.sqlite` where they are.
3. If the report names `replay.db`, move it (with its companions) there too. If you ever set `APPROVAL_SECRET` or
   `AGENTIC_OS_APPROVAL_SECRET` yourself, change the secret first, or an approval used before could be accepted again. The desktop app does not
   set one.
4. If the report names `authority.db`, `authority.db.chain` or `authority.db.usage`, move all three (with companions) there too. Then
   disconnect every agent and connect it again. Until then agents cannot propose changes. What an agent may *read* is kept with the agent's
   entry, not in these files, so a revoked agent stays revoked and a connected one can still read what you allowed.
5. Press Start.

Keep the moved files. They are the only copy of what was damaged.

## Limits

- If all approval records are removed together, nothing remains to show there were any, and the app starts as new.
- An older but consistent copy of all records cannot be told from the current one.
- A corrupt `-wal` file can make SQLite ignore its latest writes, as after a crash. This is only noticed when it makes two records
  contradict each other.
- `apps.sqlite` (installed applications) is not an approval record and is not covered by this check.
