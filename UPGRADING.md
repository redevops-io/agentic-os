# Upgrading

Read this before you move to a newer version.

## Next release: log integrity is mandatory

Applies to the first release that contains [pull request 1020](https://github.com/redevops-io/agentic-os/pull/1020). Releases before it
are not affected.

A mission is now replayed, resumed, approved, reconciled, compensated or dispatched only from an event store that proves its log is
complete and unmodified. The default JSONL event log does that. **The DuckDB and Postgres event backends cannot.**

### If you run missions on Postgres or DuckDB

This applies if you set `MISSION_EVENT_BACKEND=postgres` or `duckdb`, or construct `PostgresEventStore` or `DuckDBEventStore`.

**After upgrading, missions on that store do not run.** You can still record new missions there and read lists and timelines.
Everything that would act is refused with the reason. For Postgres this lasts until the backend has a hash chain, which is planned
and not available; no date is promised. The DuckDB backend has no hash chain either.

**Nothing is deleted or converted.** Your table or file stays as it is, and no tool moves its missions into a JSONL log.

Before upgrading, on the version you run now:

1. Finish or cancel every mission that is still open, decide or reject every pending approval, and complete any pending
   reconciliation or compensation. After the upgrade none of these can be done on that store.
2. Decide how you will run missions:
   - **Stay on your current version**, or
   - **Use the JSONL log for new missions** (below).

The JSONL log is a file on one host. If you use Postgres so that several hosts share one log, this release has no replacement for
that: stay on your current version.

### Using the JSONL log

```bash
MISSION_EVENT_BACKEND=jsonl
MISSION_EVENT_PATH=/var/lib/agentic-os/events.jsonl   # a NEW file, in a directory that exists and is writable, on durable storage
```

- Do not point `MISSION_EVENT_PATH` at your DuckDB file. A file that is not a JSONL log is refused and left unchanged.
- The log has a second file beside it, `<log>.anchor`. Keep, move and back up the two together.
- `build_production_runtime` refuses to start when the path is missing, the directory does not exist or cannot be written, the log
  disagrees with its anchor, or the log has records but no anchor. For the last case, after checking the log:
  `EventStore(path, strict=False).reanchor()`.
- These settings choose the event log only. The requirements of `AGENTIC_OS_PROFILE=production` (authority, operator
  authorization) are unchanged.

### Going back

Reinstall the earlier version and restore your earlier settings. The Postgres table or DuckDB file is unchanged apart from any
records the newer version appended to it. Missions created in a JSONL log stay in that log.

### Approval records without a checkpoint

If your approval ledger (`events.jsonl`) was made by a build that wrote no checkpoint beside it (`events.jsonl.anchor`), decisions and new
proposals are refused, and the desktop app does not start. Nothing adopts such a ledger automatically. Decide what is waiting **before**
upgrading, or use the explicit command in
[A ledger that never had a checkpoint](docs/APPROVAL_STORE_RECOVERY.md#a-ledger-that-never-had-a-checkpoint). Running it is you vouching for
the ledger: it cannot tell a ledger that never had a checkpoint from one whose checkpoint was deleted.

A checkpoint that goes missing is no longer made again by a later write, for any event log.

### Other setups that are now refused

- Your own event store, or a wrapper around one, without `check_integrity`. A wrapper must forward the wrapped store's check.
- A file log opened with `EventStore(..., anchor=False)`.
- Governed install, local-AI install, an uninstall that reads what to remove from the log, and the goal loop, on any store above.

Apart from the approval records above, if you use the default settings (JSONL or in-memory event log), there is nothing to do.
