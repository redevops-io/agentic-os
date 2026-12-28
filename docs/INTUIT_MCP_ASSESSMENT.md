# Assessment: Intuit's QuickBooks Online MCP server vs the native REST adapter

Written assessment only; no code. Source: the public repository `github.com/intuit/quickbooks-online-mcp-server` (README and LICENSE file,
read 2026-12-12; the repository moves, so re-read before relying on any line). Nothing here was run against Intuit.

## What it is

A local Node.js MCP server, **stdio transport only**, that exposes the QuickBooks Online Accounting API as tools: about **145 tools**
over 29 entity types plus 11 financial reports, named by verb (`create_*`, `send_*`, `update_*`, `delete_*`, `get_*`/`search_*`/`read_*`).
Auth is OAuth 2.0 authorization code through `npm run auth` (sandbox redirect `http://localhost:8000/callback`; production needs a
public HTTPS redirect). Configuration: `QUICKBOOKS_CLIENT_ID`, `_CLIENT_SECRET`, `_REFRESH_TOKEN`, `_REALM_ID`, `_ENVIRONMENT`.
Restriction switches: `QUICKBOOKS_DISABLE_WRITE`, `QUICKBOOKS_DISABLE_UPDATE`, `QUICKBOOKS_DISABLE_DELETE` (a disabled category is not
registered; reads are always on). Deletes of transactions need a two-step confirmation code.

## Comparison for our requirements

| Question | Intuit MCP server | Native REST adapter (this work) |
|---|---|---|
| Tool surface | ~145 tools: full CRUD for most entities, reports, `send_invoice` (irreversible). Far wider than a payout reconciliation needs | 8 read entities + exactly one write (balanced clearing JournalEntry). No update, delete, void, write-off |
| Auth / token handling | Refresh token rotated and **rewritten into `.env`** on each refresh (or the file at `QUICKBOOKS_TOKEN_STORE_PATH`). Secrets sit in a plain file next to the code; no scrubbing of error text is documented | Rotation-safe manager: persist the new refresh token *before* using the access token, 0600 file or the secret resolver, known secrets scrubbed from any error text, never printed |
| Transport / deployment | stdio subprocess on the operator's machine: one process per client, no server-side multi-tenancy | In-process provider behind the same interface as every other integration; works in the governed runtime |
| Write path through approval / receipt / read-back | A write is a model-invoked tool call. Approval would have to be bolted on around the process boundary; the tool result is the server's own answer, not an independent read-back | Approval bound to a fingerprint of the exact lines; deterministic DocNumber + `requestid`; entry read back by *querying* it and compared line by line; failures raise so the obligation engine records an exception |
| Idempotency | Not documented (no `requestid`, no pinned `minorversion` on the page read). A retried `create_journal_entry` is a second entry | Three layers (see `docs/STRIPE_QUICKBOOKS_INTEGRATION.md`) |
| Exact money | Not documented; a JS number type is the default risk | `Decimal` end to end, integer minor units, a third decimal refused |
| Accounting policy (open dispute item, refund tied to its invoice) | None: it is a thin API wrapper | Enforced, and checked by the shared accounting-parity suite |
| Licence | **Conflict**: the README says MIT; the repository's `LICENSE` file is Apache-2.0 (header "Apache License, Version 2.0", Intuit 2025). Either permits our use; legal review should settle which governs before it is shipped or redistributed | Ours |
| Maturity | 471 stars, 161 commits on main, 12 open issues; **no releases or tags**, a CHANGELOG without versions. Pin a commit, not a version | Contract-tested, not live-verified |
| Data-use terms | Same Intuit developer terms apply to anything it returns; routing results through a model host adds the external-model questions the provider-policy registry already marks UNKNOWN | Provider returns whitelisted fields, persists nothing |

## Recommendation: keep the native REST adapter as the governed write path; the MCP server is optional, read-only, and behind the bridge

1. **Writes: native only.** The one write we need is narrow, must be idempotent and approval-bound, and must be proven by an independent
   read-back. The MCP server's tools cannot give those guarantees without wrapping them in more code than the adapter itself, and it
   would expose delete/update/send tools to a model.
2. **Reads: the MCP server is a reasonable complement** for exploration (the 11 reports, ad-hoc entity searches the adapter does not
   implement), provided it runs with `QUICKBOOKS_DISABLE_WRITE=true`, `QUICKBOOKS_DISABLE_UPDATE=true`, `QUICKBOOKS_DISABLE_DELETE=true`,
   with a dedicated token store path outside the repository, and **only through the generic governed MCP bridge** another workstream
   is building (tool allow-list, per-call receipts, response treated as untrusted, no persistence of results).
3. **Not both for the same job.** Do not let the model choose between the adapter and the MCP server for reconciliation; the
   reconciliation engine always uses the adapter.
4. **Before any use**: resolve the MIT/Apache-2.0 conflict; pin a commit and review the diff on update (no releases to pin); confirm
   with Intuit that agent/MCP access is permitted under the developer terms for our app; run it against the sandbox company first.
5. **Revisit** if Intuit ships a versioned release with `requestid` support, an HTTP transport and a documented token-store
   contract: then it could replace the adapter's *read* surface (never the governed write).
