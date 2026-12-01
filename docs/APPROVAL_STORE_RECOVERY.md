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
| `replay.db` | used single-use authorizations |
| `authority.db`, `authority.db.chain` | what each agent may do, what was revoked, and the checkpoint of that record |
| `authority.db.usage` | how much of each agent's authority has been used |

A database may have companion files (`-wal`, `-shm`, `-journal`). A database and its `-wal` or `-journal` file belong together.

As the desktop app ships, approving or rejecting a change uses nothing recorded in `replay.db`: single-use authorizations are signed, and the
app sets no signing secret. The app still treats the file like the other records: if it is missing or unusable, it does not start, and takes no
decision.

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

**Restore from your own backup.** Restore the whole `authority` folder as one set, never a single file. The app does not notice that a backup
is old. After a restore of the whole folder, changes you approved or rejected since the backup can show as waiting again, and approving one can
run it (see [Older files put back](#older-files-put-back)). A backup also does not hold later revocations or later used single-use
authorizations. Check each connected application, and your list of agents, before approving anything.

**Start new approval records.** This is your explicit choice, and it loses, in the app:

- every change waiting for your approval (none of them will run);
- the history of what was approved and rejected;
- the memory of requests already made. **A proposal you rejected can come back as a new one**, with nothing to show that you rejected it.
  It runs only if you approve it. For anything else an agent sends again, what happens depends on the operation, and only application
  installs were tested: there, installing a version that was already installed was refused when the agent proposed it. Check the application
  before approving.

The records in your connected applications are not touched. To do it:

1. In `authority/writes`, make a new folder, for example `damaged-<date>`.
2. **Move** (never delete) into it those of these that exist: `requests.sqlite`, `events.jsonl`, `events.jsonl.anchor`, `proposals.sqlite`,
   and any file with one of these names followed by `-wal`, `-shm` or `-journal`. Move all four, including the ones that are not damaged. If
   you move only the list or only the ledger, the other one shows it is missing and the app refuses to start. Leave `apps.sqlite` (your
   installed applications) and `corrections.sqlite` where they are.
3. If the report names `replay.db`, move it (with its companions) there too. If you ever set `APPROVAL_SECRET` or
   `AGENTIC_OS_APPROVAL_SECRET` yourself, change the secret first, or a used single-use authorization could be accepted again. The desktop app
   does not set one.
4. If the report names `authority.db`, `authority.db.chain` or `authority.db.usage`, move all three (with companions) there too. Then
   disconnect every agent and connect it again. Until then agents cannot propose changes. What an agent may *read* is kept with the agent's
   entry, not in these files, so a revoked agent stays revoked and a connected one can still read what you allowed.
5. Press Start.

Keep the moved files. They are the only copy of what was damaged.

## Older files put back

The checks compare the list and the ledger in three ways: every request in the list must be in the ledger, every request the ledger shows
as approved or rejected must be in the list, and no request may show as waiting that the ledger shows as already decided. The second check
is also made at the moment you decide something: if the list has lost a request the ledger shows as decided, nothing is decided and the
screen says the record is unavailable. These cases were tested with application installs, by putting older files back while the app was
closed. Nothing ran without a new approval in any of them.

| What was put back | What this version does |
|---|---|
| An older list that shows as waiting requests decided since | **Noticed.** The app does not start |
| An older list from before later requests were made, when one of those was decided since | **Noticed.** The app does not start |
| An older list that lacks only requests that are still waiting | Not noticed. The waiting requests are gone from the list, and the screens show what the list holds: **if nothing else is waiting, the app says that nothing needs you** |
| The list, ledger, checkpoint and proposals record, together, from an earlier moment | Not noticed. Requests decided since show as waiting. Approving an install rejected since ran it. Approving one approved since ended as `failed`, because that version was still installed |
| The whole `authority` folder from an earlier moment | Not noticed. Requests decided since show as waiting, and approving them ran them, the approved one for a second time (the restore had also undone its install) |
| An older ledger and checkpoint beside the current list | Not noticed. Decided requests stayed decided, and the waiting one could still be approved. The ledger no longer showed the decisions made since |

In the fourth and fifth rows the list and the ledger agree with each other, so there is nothing to compare. In the third row the ledger
cannot be told from what a crash leaves: the service writes a request to the ledger before it adds it to the list, so a crash between the
two leaves a request that was never shown to anyone, and refusing to start for it would lock people out of a profile that is only
unfinished. The same crash cannot lose a request that was decided, because a request is added to the list before it can be decided and is never
removed. That is why the check is made only for requests the ledger shows as decided. Do not read "nothing needs you" as proof that nothing
is waiting after a restore from a backup.

## Limits

- An earlier version that found `requests.sqlite` missing started a new, empty list without saying so. If requests were decided before the loss
  and the profile was used afterwards, this version stops with the second check above, because the ledger shows decisions that the new list
  does not hold. The files are preserved. Recover as above.
- If all approval records are removed together, nothing remains to show there were any, and the app starts as new.
- A corrupt `-wal` file can make SQLite ignore its latest writes, as after a crash. This is only noticed when it makes two records
  contradict each other.
- `apps.sqlite` (installed applications) is not an approval record and is not covered by this check.
