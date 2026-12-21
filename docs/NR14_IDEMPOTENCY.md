# NR-1.4 idempotency and shared decisions

Baseline e989e767 with the NR-1.2 and NR-1.3 candidate deltas reviewed separately. The inventory covers kernel execution paths. External product packaging remains in NR-0.1.

| Path | Existing contract and durable boundary | Remaining work |
|---|---|---|
| Mission and fork | MissionRuntime, ForkController, NodeDispatched and BranchStarted, UsageLedger and AuthorityGuard.resolve_dispatch bind an attempt. SqliteLedger checks claims inside the settlement transaction. | Preserve UNKNOWN through process death. Never let a cache miss or a released reservation alone grant retry. Exercise the lifecycle after delegation. |
| Business write | Gateway business-key EvidenceVerifier, dispatch digest, provider read-back, once key and reservation accounting | Direct AgentGateway.reconcile_call validates evidence shape only. Reuse the mission verifier and atomic settlement. Do not publish caller output. |
| Gateway retry | IdempotencyStore.begin, complete, abandon and seed. InMemoryIdempotencyStore serializes a process. _idempotency_gate checks present authority before replay. NR-1.3 adds delegation scope checks. | Share claims and results across workers. Bind completion to the winning claim. Keep ambiguous writes pending, preserve conflicts and recheck egress. Never deserialize executable data. |
| Approval | InboxApprovalStore handles expiry, exclusion and consumption. McpApprovalStore extends the fingerprint. Mission grants are already events. SqliteReplayGuard protects signed token reuse. | Share inbox decisions and consume once across processes without changing the operator identity or the approval policy. Preserve specialized fingerprint hooks. |
| Log and receipts | mission/store.py verify_chain and mandatory log integrity checks cover mission events. | Do not infer external execution from log integrity or a receipt. No external signing or custody changes. |
| Other stores | The deal-to-cash journal, governed MCP call records and application outboxes retain their own operation keys. | No migration of domain records into a generic cache. Domain-specific read-back remains necessary. |

Coverage for this inventory includes test_agent_gateway_idempotency_store, test_gateway_unknown_outcome, test_gateway_resend_guard, test_approval_token, test_resolution_processes, test_inbox_approval_hardening, test_log_integrity_mandatory and test_fork_reconciliation_parity. The baseline run covered a subset. A surviving in-flight record is evidence of uncertainty. Its age is never proof of absence.

## Implementation and operational limits

A trusted host can configure the existing gateway with `InboxApprovalStore(db_path=...)` and `SqliteIdempotencyStore(path)` from `agentic_os.agent_gateway.approvals` and `agentic_os.agent_gateway.idempotency`. Use dedicated local files inside a private directory, shared by all workers of one deployment. On POSIX the database owner must match the process and group and other access must be disabled. Secure the directory and Windows ACLs separately. SQLite locking on a shared network filesystem is outside this qualification. No configuration or service defaults are changed.

The SQLite store returns the winning claim's opaque owner in the second field of the NEW response. The gateway passes this handle only to that invocation's completion or abandonment. The durable row records the dispatch lease before the handler runs. A restarted worker needs a verified resolution for that same lease to recover an uncertain write. A positive resolution without a verified result returns an already-executed refusal. Only an authoritative negative can clear a dispatched row for retry. A crash between reserving a key and recording its lease may require operator investigation. Never clear a claim just because it is old.

Completed reads expire. Writes and unresolved calls are retained. At capacity the store refuses new keys. Monitor storage and protect the files as application data. Results may contain sensitive output held for a later egress decision. No automatic purge, backup policy, external signing or cross-host coordination is introduced.

For protected mission capabilities configure the existing ProbeRegistry via `probe_refs` and list additional capabilities in `readback_required`. An absent required adapter refuses the send. An inconclusive read after dispatch keeps the attempt unresolved. Evidence must bind the provider observation to the recorded operation and its full result. Production provider qualification and activation remain separate.
