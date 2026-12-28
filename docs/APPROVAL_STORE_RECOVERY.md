# Approval records that are damaged or cannot be used

Purpose: what the desktop app does when a saved approval record cannot be used, and how a person recovers.

Implementation: `agentic_os/approval_stores.py` (the checks and the diagnostic), `agentic_os/projects_entry.py` (the check runs before any
record is opened), `agentic_os/governed_writes/service.py` (`records_problem`, the check before a decision; `request`, which records that a
row is in the list; `adopt_waiting`, which does the same at start for requests that were already waiting),
`agentic_os/projects/pending.py` (the pending reader's health check), `deploy/launcher/src-tauri` (the launcher shows the report).
Tests: `tests/test_approval_store_damage.py`, `tests/test_request_listed.py`, `tests/test_ledger_checkpoint.py`, and `real_sidecar_with_a_damaged_approval_record_says_why_in_the_window` in the launcher.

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
| `writes/apps.sqlite` | **not an approval record**: the installed applications and their records, which approved installations are written to |
| `writes/corrections.sqlite` | **not an approval record**: the journal of payment corrections (empty on the desktop, where none can be granted) |
| `dashboards/dashboards.sqlite` | **not an approval record**: the dashboards' saved views, metric history and reported test results |
| `capture.db` (in the state folder itself) | **not an approval record**: the notes and reminders a person tracks in Today |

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

`apps.sqlite` is checked for two things only: that it is a usable database this user can read and write, and that it holds at least one
application when the list shows an installation as approved and carried out. Nothing in the app removes an application, and an application is
written there before its request is marked as carried out, so an empty or missing file in that case is a loss. Before this check the app started
over an empty file, the installed applications were gone, and the approvals still said "Done and verified". An older `apps.sqlite` that still
holds one application is not noticed, whatever was installed after it was copied.

**One case starts normally:** an unfinished last line in the ledger that the checkpoint does not cover, as a crash or a full disk during a
write leaves it. A copy of the whole ledger is kept first, as `events.jsonl.unfinished-<digest>`, because the next write removes that line.

**While running.** If a record goes missing, is replaced, cut short, emptied or made unreadable after the start, the pending state is reported
as unavailable (or as the last known list, marked out of date). Before every decision the whole ledger is also read from disk and checked, so a
change inside it that keeps its size is found then. The decision is refused before the request is claimed, and the request stays waiting. Quit
and start the app to see the full report.

**A checkpoint that goes missing is not made again.** While `events.jsonl.anchor` is missing, damaged or disagrees with the ledger, nothing is
appended to the ledger: decisions are refused, new proposals are refused as unavailable, and this holds after a restart too. Put the file back
(restore the whole folder as one set) to continue. A new ledger gets an empty checkpoint before its first record, so a crash or a full disk during
the first writes leaves a ledger that opens; a ledger with records and no checkpoint is never given one by a write, however few records it holds.
A decision is also refused when this running service has itself refused the ledger since it started (a file moved away and put back, say); the
request stays waiting, and starting the app again decides it.

`dashboards/dashboards.sqlite` is checked so that a damaged one is explained and kept, in place of a traceback: it must be a database this user can
read and write, that is not locked, and any of its tables that are there must have the columns this version reads. See
[dashboards.sqlite](#dashboardssqlite) for why only that. `capture.db` is checked the same way: see [capture.db](#capturedb).

Before an approval is claimed, the file it writes to is checked as well: for an application install, `apps.sqlite` must still be the file the
service opened, be there and be readable and writable; and for any action that builds the payment-correction journal, `corrections.sqlite`
must be readable and, if the service has not opened it yet, must start like a database. Otherwise the decision is refused as unavailable and the
request stays waiting. Before this, such an approval was used up: the request ended as `outcome_unknown` with nothing installed. Rejecting
needs neither file. A read-only or empty `corrections.sqlite` is not refused.

**What this cannot promise.** The checks find damage, and records that disagree with each other. Records that were all put back from an earlier
moment, or a list that lacks only a request the ledger never recorded as listed (see below), agree with themselves, and the app then shows what
its records hold, which can be out of date or incomplete without any mark that says so. Those cases are listed in [Older files put back](#older-files-put-back) and
[Limits](#limits).

## What you can do

### A ledger that never had a checkpoint

Builds from before the checkpoint existed (for example `v0.4.34`) wrote `events.jsonl` alone. With such a ledger this version refuses decisions (503) and new
proposals, and the desktop app and the Projects container do not start ("the file is missing"). Nothing adopts it automatically, and a ledger two crashes or disk-full failures
left with records and no checkpoint is in the same state. There is one explicit command:

```bash
# desktop app: the sidecar program of the installed app
redevops-sidecar records adopt-checkpoint
# server or source installation
agentic-os ledger adopt-checkpoint --writes-dir "$WRITES_DIR"   # the folder with events.jsonl and requests.sqlite
# any other event log (no list to compare with); NOT for this ledger: --log on events.jsonl beside requests.sqlite is refused
agentic-os ledger adopt-checkpoint --log /path/to/events.jsonl
```

The ledger beside `requests.sqlite` is adopted only with `--writes-dir` (or the desktop command): that is the route that compares it with the
list, and the checkpoint it leaves cannot be replaced afterwards.

**This command cannot tell a ledger that never had a checkpoint from one whose checkpoint was deleted**, and it cannot tell whether records
were removed from the end of either. Running it with `--confirm` is you, the operator, vouching for this ledger. If your ledger had a checkpoint
and it is gone, restore from a backup or start new approval records (below) instead.

1. Stop the app or service (the command refuses while a running service has announced that it uses the ledger; a service on another computer,
   another user's temporary folder or a container or systemd unit with its own temporary folder is **not seen**, and adopting under it lets it
   take decisions again without a restart: stop everything that uses the ledger whether or not the command says it saw one), and copy the whole `authority` folder somewhere safe. Run the command with the same settings as the service (the
   record paths and, if you set one, `AGENTIC_OS_ANCHOR_KEY`), or the checkpoint it writes will not be accepted.
2. Run the command without `--confirm`. It changes nothing. It shows the ledger's path, how many records it holds and from when, how many no
   hash covers (nothing shows those are unaltered), its SHA-256, and every request in the list with its state. Check these against what you
   know, and against your connected applications.
3. To adopt, run it again with `--confirm <the SHA-256 shown> --by <your name>`.

A ledger whose last line a crash tore is adopted: the unfinished line was never acknowledged, so it is set aside, as the start check does. A
copy of the whole file is kept first (`events.jsonl.unfinished-<digest>`), the command says where, and no complete record is dropped.

It refuses, and changes nothing, if a checkpoint file exists (whatever its state), a ledger record other than the last is incomplete, blank,
unreadable, out of sequence or does not match its hash (the message names the line; the command repairs nothing: restore a backup, or keep a copy
and correct that line by hand), hashes stop partway through the ledger, the list and the ledger disagree about any request, another approval record
fails the start check, or the ledger changed since it was shown.

When it adopts, it appends one `CheckpointAdopted` record (who, when, the digest, the number of records no hash covers, the requests that were
waiting) and writes the checkpoint. It does not write to the list: **nothing is approved, rejected or run**, and each waiting request still
needs a person's decision.

It makes the checkpoint ready before it writes the record, so if the checkpoint cannot be written (a full disk) the ledger is unchanged and it
says "Nothing was changed". If the record was written and the checkpoint was not, it says that, plainly (something WAS changed), and running it
again writes only the checkpoint and appends nothing a second time.

The checks are the list and ledger comparisons of [Older files put back](#older-files-put-back); what that section says they cannot notice,
this command cannot notice either.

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
   installed applications) and `corrections.sqlite` where they are, unless the report names one of them (see below).
3. If the report names `replay.db`, move it (with its companions) there too. If you ever set `APPROVAL_SECRET` or
   `AGENTIC_OS_APPROVAL_SECRET` yourself, change the secret first, or a used single-use authorization could be accepted again. The desktop app
   does not set one.
4. If the report names `authority.db`, `authority.db.chain` or `authority.db.usage`, move all three (with companions) there too. Then
   disconnect every agent and connect it again. Until then agents cannot propose changes. What an agent may *read* is kept with the agent's
   entry, not in these files, so a revoked agent stays revoked and a connected one can still read what you allowed.
5. Press Start.

Keep the moved files. They are the only copy of what was damaged.

### The report names `apps.sqlite`

It holds your installed applications and their records. The report says either that the file cannot be used (damaged, not a file, or in
another format), or that it holds no application although the list shows installations as approved and carried out. In the second case the file
was lost, emptied or replaced, and the app was stopped from starting over it: before this check it would have started with those applications
gone while the approvals said "Done and verified". Nothing was changed.

- **If you have a copy of the file from before** (a backup of the `authority` folder has one), put `apps.sqlite` back as it was, with the app
  closed. Applications installed after that copy are not in it, although the approvals show them as done. Install them again.
- **Or start new approval records** (above). The app then starts without the applications and the records that `apps.sqlite` held, and you
  install them again. If the report said the file cannot be used, move `apps.sqlite` (and its `-journal` file) into the same new folder too.
  If the report said it holds no application, leave it where it is: once the list no longer shows an installation as carried out, an empty
  file is no loss. The moved files are kept, and the records in the moved `apps.sqlite` can be read with any SQLite tool.

### The report names `dashboards.sqlite`

It is not an approval record and nothing in it decides anything. The report says it cannot be used (damaged, cut short, not a file, in another
format, read-only, unreadable or locked). Nothing was changed. With the app closed, put back a copy of the file from before (with its `-wal` and
`-shm` files), or **move** `dashboards.sqlite` and those files out of the `dashboards` folder (never delete them) and start the app: it makes a new,
empty one. You then lose the saved views, the metric history and the test results that were reported to it; their reporter must send them again.
The approval records are not involved, so do not start new approval records for this.

### The report names `capture.db`

It holds the notes and reminders you tracked in Today, and nothing in it decides anything. The report says it cannot be used (damaged, cut short, not a
file, in another format, a table of the same name with other columns, read-only, unreadable or locked), or that notes were saved and the file holds none
now. Nothing was changed. With the app closed, put back a copy of the file from before (with its `-wal` and `-shm` files), or **move** `capture.db`,
`capture.db.used` and those files out of the state folder (never delete them) and start the app: it makes a new, empty one, and the notes and reminders
in the moved one are then gone from the app. The approval records are not involved.

### An approval is refused as unavailable and the request keeps waiting

Quit the app and look at the file the message names. For `apps.sqlite`, make it readable and writable for your user, or restore it as above. For
`corrections.sqlite`: if it is not a database, move it aside (never delete it) and start the app; the next approval makes a new, empty journal.
On the desktop it holds nothing, because no payment correction can be granted there.

## Older files put back

The checks compare the list and the ledger in five ways: every request in the list must be in the ledger; every request the ledger shows as
approved or rejected must be in the list; no request may show as waiting that the ledger shows as already decided; every request the list
shows as approved, rejected or carried out (`executed_verified`, `executed_unverified`, `no_change`, `previewed`, `rejected`) must have its
approval or rejection in the ledger; and every request the ledger records as listed (`RequestListed`, below) must be in the list. A request that
ended as `failed`, `expired` or `outcome_unknown` may lack a decision, and is not checked for one. The second, fourth and fifth are also made at the
moment you decide something: if the list has lost a request the ledger shows as decided or as listed, or shows one as decided that the ledger has no
decision for, nothing is decided and the screen says the record is unavailable. These cases were tested with application
installs, by putting older files back while the app was closed. Nothing ran without a new approval in any of them.

| What was put back | What this version does |
|---|---|
| An older list that shows as waiting requests decided since | **Noticed.** The app does not start |
| An older list from before later requests were made, when one of those was decided since | **Noticed.** The app does not start |
| An older ledger and checkpoint beside the current list, when the list shows a request as decided that the ledger does not | **Noticed.** The app does not start |
| An older list that lacks a request that is still waiting, made or adopted by this version (`RequestListed` is in the ledger) | **Noticed.** The app does not start, and says the list lacks requests the ledger records as already in it |
| An older list that lacks only a request that is still waiting and has no `RequestListed` record: one made by an earlier version and not yet adopted, or one whose record could not be written | Not noticed. The waiting request is gone from the list, and the screens show what the list holds: **if nothing else is waiting, the app says that nothing needs you** |
| The list, ledger, checkpoint and proposals record, together, from an earlier moment | Not noticed. Requests decided since show as waiting. Approving an install rejected since ran it. Approving one approved since ended as `failed`, because that version was still installed |
| The whole `authority` folder from an earlier moment | Not noticed. Requests decided since show as waiting, and approving them ran them, the approved one for a second time (the restore had also undone its install) |
| An older ledger and checkpoint beside a list that shows nothing as decided | Not noticed: there is nothing to compare |

In the "Not noticed" rows the list and the ledger agree with each other, so there is nothing to compare. The service writes a request to the ledger before it adds it to the list, so a crash between the two leaves a request that
was never shown to anyone, and a check that only looked at the ledger would stop a healthy profile at every start. That is why `RequestListed`
exists: the service appends it to the ledger only after the row is in the list, so it never exists without its row, a crash or a failed write
between the two leaves none, and rows are never removed. A request that was decided cannot be lost by the same crash, because it is added to the
list before it can be decided and a decision is written to the ledger before the request is marked as decided.

**Requests that were already waiting when this version was installed** have no `RequestListed`. At the next start the service gives one to each
request that is still waiting (`adopt_waiting`), and only when the list and the ledger agree on every request, so it never adds a record on
top of damage. It writes ledger records of that one kind and nothing else: it creates, changes and removes no row, decides nothing, and leaves
the request waiting; a request that is approved, rejected, expired or failed gets none. Starting again adds nothing. A stop in the middle leaves
the profile usable, and the next start finishes. Until a request has its record, the "no `RequestListed` record" row above applies to it. Do not read "nothing needs you" as
proof that nothing is waiting after a restore from a backup.

An unlikely case: after a power loss on a system that does not flush to the platter on a plain sync (macOS), the end of the ledger can be lost
while the list, which was written after it, survives. The fourth check would then stop the app although nothing was restored. The files are
untouched, and the recovery above applies. This was not tested.

## Limits

These are known, tested where the test is named, and not changed by this check.

- **A disk that fills after a request is claimed.** If the ledger cannot be written after the request was claimed, the approval ends as
  `outcome_unknown` ("the runtime stopped; check the application"): nothing is installed, and the person's approval is used up, so the agent
  must propose again. A crash right after the claim leaves the request in `deciding`, which later ends the same way. This fails closed and is kept
  on purpose: putting the request back as waiting could not be shown to be safe, because after a power loss the ledger's last record can be lost
  although the change was made.
- An earlier version that found `requests.sqlite` missing started a new, empty list without saying so. If requests were decided before the loss
  and the profile was used afterwards, this version stops with the second check above, because the ledger shows decisions that the new list
  does not hold. This is a lock-out of that profile until the recovery above is done. The files are preserved.
- If all approval records are removed together, nothing remains to show there were any, and the app starts as new. The ledger alone (with or
  without its checkpoint) deleted while the list holds requests is not that case: the app does not start ("the file is missing, although other
  records show it was in use"), makes no ledger of its own, and starts again once the file is put back. This is tested for both cases.
- A request's `RequestListed` record is lost, or never written, when the ledger could not be written at that moment (a full disk, a crash after
  the row and before the record). The request works as before and is protected from the next start on, by adoption, if it is still waiting.
- Anything that removes a row from the list must keep the `RequestListed` check true. Nothing does today (`_erase_old` only clears a finished request's
  stored inputs).
- After a power loss on a system that does not flush on a plain sync (macOS), a `RequestListed` record can survive while the row, written just
  before it, does not. The app then stops and says the list lacks a request the ledger records. That is a real loss of a waiting request, reported
  as one. This was not tested.
- A corrupt `-wal` file can make SQLite ignore its latest writes, as after a crash. This is only noticed when it makes two records
  contradict each other.
- The "reopened" check (a request waiting that the ledger shows as decided) could in theory stop the app after a power loss, if the claim of a
  request was lost while a later write to the ledger survived. `requests.sqlite` keeps a rollback journal and syncs fully, which narrows this to
  the last commit; it was not tested.
- `replay.db` is made again, empty, at run time when it is deleted while the app runs. The next start passes.
- With the authority record unreadable while the app runs, the Today screen still answers with an error.
- `dashboards.sqlite`: see below. The media and market stores were not tested.
- An older `apps.sqlite` that still holds an application passes; so does an older or missing `corrections.sqlite`.

## dashboards.sqlite

It holds the dashboards' saved views (layouts and filters), the metric history behind their trend lines, and test results that a person or a
service reported to the dashboards. It is not read for any decision about who may do what: access to a dashboard or a project comes from the
dashboards file and the signed-in person, a saved view stores only filter values, and approving, rejecting and
running a change never read it. Because of that, and because of what each damage does (below), it stays outside the approval checks, with the
start check above. This was tested on the source and on the published 0.1.6, 0.1.7, 0.1.8 and 0.1.9 builds, with the file damaged in each way
(evidence: `damaged-store/dashboards`).

| Damage | What happens now | Before this check |
|---|---|---|
| garbage, cut short, a folder, other tables, the right table names with other columns, unreadable, read-only, locked | the app does not start and says what is wrong; the file is kept byte for byte | a traceback; for other columns the file was first changed (its log mode is set before its tables are looked at); read-only started, then the dashboards answered with errors |
| empty or missing | the app starts with a new, empty one. The QA dashboard is then not offered: the desktop app does not list it until test results are reported again, and a server says "no test results have been reported to this deployment"; saved views are an empty list; trends are empty with no change shown. Nothing shows a clean zero | the same |
| an older copy | starts, and shows what that copy held: the QA dashboard shows the older results, including a pass that a later failing run had replaced. Nothing marks it as old | the same |
| removed while the app runs | views saved afterwards are listed at once and are gone after a restart | the same |

The last three rows are limits: nothing in the file or around it says it was lost or is old, and a person who removes or restores a file under a running
app is not stopped.

## capture.db

It holds the notes and reminders a person tracks in Today. Today lists a reminder from it when it is due, and counts it in the headline. A file
`capture.db.used` beside it is written when the first note is saved (and for a store that already holds notes, when it is first opened).

**What the headline counts.** "N things need your decision" and "Nothing needs you right now" count the items of Today in the state `needs_action`: the
approvals waiting for you, the attention items, and the reminders that are due. They do not count a reminder that is not due yet or is snoozed, or a
note waiting for a clarifying answer. While the saved notes cannot be read, or are still being read, the headline does not say "Nothing needs you": it
says "Reminder status unavailable — saved notes could not be read." (or "Reminder status loading — saved notes are being read."), after the number of things
that need you when there are some.

**The typed state.** Today's feed has `captures: {state, authoritative, reason, cannot_tell}`, the fields of the pending reader's state. `state` is `ok`,
`loading` (the saved notes are still being read after a request waited 3 seconds for that read, which normally takes a few milliseconds), `unavailable` (they cannot be read, or are gone) or `unsupported` (this deployment keeps
none). With anything but `ok`, `supports.capture` is false (no Quick Capture box), and the capture routes answer 503 `capture_unavailable`. The
saved reminders are loaded before the feed is answered, once: requests that arrive together wait for the same load and all carry the result (`ok` or `unavailable`).

**A note that cannot be saved.** The note, its reminder and any change it made to a case are taken back, so nothing is shown that was not saved, and a
write that did land before the failure is taken back too. The 503 carries `draft` (what was typed) so the screen can show it again; sending it again
saves it once. The same holds for archiving a note and for choosing a case for one.

| Damage | What happens now | Before |
|---|---|---|
| garbage, cut short, a folder, other tables, a table of the same name with other columns, unreadable, read-only, locked | the app does not start and says what is wrong; the file is kept byte for byte | the app started and Today, the whole screen, answered with an error; for other columns the file was first changed (its log mode is set before its table is looked at) |
| empty, missing, or its notes deleted, **after a note was saved** (the marker is there) | the app does not start and says that notes were saved and the file holds none; at run time the state is `unavailable` and nothing is saved over it | the app started empty and said nothing |
| empty or missing, **no note was ever saved** (no marker) | a verified fresh profile: starts empty, `ok` | the same |
| empty or missing, and no marker (a profile made before the marker existed, or one whose marker is gone too) | starts empty and Today does not say that notes were lost. This is a limit: nothing shows that any were | the same |
| an older copy | starts and shows the older notes, with nothing marking it old | the same |
| the store cannot be read, is locked, is cut short or is replaced, after the app started | `unavailable` at the next Today (a bounded read-only check of the file on disk, kept 2 seconds) for as long as it lasts; the next request after it can be read is served without a restart, with nothing lost or doubled | a bare 500 |

Recovery for a lost store: put the file back (with its `-wal` and `-shm` files), or **move** `capture.db`, `capture.db.used` and those files out of the
folder (never delete them) and start the app: it makes a new, empty store, and the notes and reminders in the moved one are then gone from the app.

A saved reminder is in the first Today of a new run. Before, the reminders were loaded only when the list of captures was first asked for, so a due
reminder was missing from the first Today after a restart, and the headline said "Nothing needs you right now", until the page was reloaded (seen in
a real browser on the published 0.1.9 with the pinned UI).
