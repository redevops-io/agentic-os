# ADR: MCP tools as governed capabilities

Status: proposed. Code: [`agentic_os/governed_mcp`](../agentic_os/governed_mcp/__init__.py). Example configs: [`examples/governed_mcp`](../examples/governed_mcp/stripe.mcp.yaml). Evidence level: **fixture-tested only** (a stdio fake MCP server and in-process fakes). Nothing has been run against a real MCP server, Stripe, QuickBooks or any credential.

## Decision

An MCP tool is not trusted because the server says so. It becomes callable only when an operator **declares** it in a config file; the bridge then makes it an ordinary Agent Gateway capability, so the existing permission, authority, approval, idempotency and audit machinery applies unchanged. No new orchestration framework is added. Server-supplied text and hints (`description`, `annotations.readOnlyHint`, `title`) are data to be hashed and displayed as untrusted, never inputs to a decision.

## How a tool becomes a governed capability

| Step | What carries it | Rule |
|---|---|---|
| 1. Discovery | `MCPClient.discover()` in context-runtime (paginated `tools/list`, typed descriptors, timeouts, size cap) | Discovery only fills a candidate list. Tools not declared in the config stay invisible ("unknown capability"). |
| 2. Typed contract | `governed_mcp.schemas` | The published argument schema is the server's `inputSchema` with all prose removed. Unenforceable schemas (unresolved `$ref`, etc.) quarantine the tool. |
| 3. Permission tier | Operator config, then `AgentGateway` permission check | Tier (`read`, `write`, ...) and side-effect class come from the config. `readOnlyHint` is ignored. Default is deny. |
| 4. Approval | `InboxApprovalStore` plus the additive `fingerprint_of`/`binding_of` hooks in `agent_gateway/approvals.py` | The approval fingerprint covers server id, tool, **pinned schema hash** and canonical arguments. Approval for arguments X is not valid for Y. Single use, expiring, no self-approval (existing behaviour). |
| 5. Execution | `GovernedMcpBridge.execute` | Before sending a write, the bridge re-lists the server and compares the descriptor hash with the pin. A mismatch refuses the call and quarantines the tool. |
| 6. Receipt | `ActionReceipt` (`SUCCEEDED`/`FAILED`/`HELD`, plus `UNKNOWN`) and the hash-chained `EventStoreAuditSink` | Every call, including refusals, yields a receipt and an audit entry. |
| 7. Read-back | `ObligationEngine.discharge` (reused with a no-op action), declared read tool or native verifier | A write is only `VERIFIED` when an independent read agrees. The read-back plan is declared by the operator, not by the server. |
| 8. Durable state | `McpJournal` on `EventStore` (`PLANNED`, `SENT`, `UNCERTAIN`, `VERIFIED`, `UNVERIFIED`, `REFUTED`, `FAILED`, `COMPLETED`) | `SENT` is persisted **before** the request leaves. Open states block an identical write. |
| 9. Recovery | `recover_call`/`recover_all`, `reconcile_call`, Mission `ProbeRegistry` | A timeout after send, or a crash, leaves the call `UNCERTAIN`. Recovery runs read-back only. It never resends a non-idempotent write. A human can `resolve` with evidence. |
| 10. Missions | `build_operator`, `register_probes` | Mission operators carry the same gate; `_approval` is delivered only after a grant; underscore-prefixed keys are never forwarded to the server. |

Split between repositories: context-runtime gets only backwards-compatible generic hooks (timeouts, typed failures that say whether a request was sent, discovery result, descriptor fingerprint). All governance lives in agentic-os behind a duck-typed `McpTransport` protocol, so agentic-os does not need a context-runtime release to be installed. The stdio tests skip with an explicit reason until that release exists.

## Provider data-use policy (fail closed)

Provider restrictions must not be bypassable by routing through MCP. The policy of record is the shared provider data-use registry ([`provider_data_use.yaml`](../agentic_os/integrations/business/provider_data_use.yaml), operator guide [PROVIDER_DATA_USE_POLICY.md](PROVIDER_DATA_USE_POLICY.md), decision record [ADR](adr/ADR-provider-data-use-policy.md)). The bridge adds no policy of its own.

- **One engine.** `RegistryPolicyResolver` asks the registry's `decide()` one question per data use for the declared provider and capability and reports which uses it would allow now. Nothing is re-implemented here.
- **Unknown denies.** Unknown provider, unknown capability, an UNKNOWN or PROHIBITED dimension, an unmet condition, an unregistered agent where the provider requires registration on the MCP channel, or unacknowledged metering: the use is not in the set, so the call is refused before anything is sent. The engine's own denial code is kept in the receipt.
- **Conditions come from the deployment.** `conditions=` on the bridge are attested by whoever runs it. The agent cannot supply them and the MCP file cannot declare them.
- **The file only narrows.** `policy.permitted_uses` in the MCP file is intersected with the registry's answer.
- **Same tags as native data.** Every result carries the shared label (`gate.tag_mcp`, with the `mcp:<server>` hop) under `provenance.data_use`. `Provenance.derive` merges labels, so derived data keeps every input's restrictions. `McpTaggedEgress` rebuilds the tagged value and passes it to `DataUseEgressPolicy`; a result whose label is missing or fails its seal is withheld for a registered provider.
- **The examples resolve against the shipped registry and are still denied by it.** On the integration branch the example capability names are registered (Stripe: `billing.payout.read`, `billing.refund.execute`; QuickBooks: `accounting.invoice.read` plus the MCP-only `accounting.company.read`, `accounting.report.read`, `accounting.invoice.create`, registered as `AVAILABLE_UNVERIFIED`), so none is `policy_unknown`; but the registry does not record agent registration on the MCP channel as done (Stripe: required and unregistered; QuickBooks: unknown), so no use is permitted and every example call is refused (`use_not_permitted`) until that fact changes in `provider_data_use.yaml`. That is a change to the shared registry, owned elsewhere.

## Threat model

| Threat | Mitigation | Test |
|---|---|---|
| Prompt injection in tool results or descriptions | Prose stripped from published schemas; results sanitised (control characters, depth, item and size caps) and returned as data; nothing in a result alters tiers, approvals or routing | malicious description and result |
| Tool-description poisoning | Descriptions are hashed into the pin and shown to approvers as untrusted; never forwarded to the model unsanitised | hostile descriptions never reach the agent |
| Rug-pull after approval | Pin/hash at approval; schema hash is part of the approval fingerprint; live re-list before writes; change means refuse and quarantine | changed schema after approval |
| False `readOnlyHint` | Ignored; operator tier decides | false hint does not unlock a write |
| Name collision or shadowing | Duplicate names across or within servers quarantine the tool; capability names include the server id | a duplicate tool name quarantines it |
| Oversized or hostile output | Transport cap (`max_response_bytes`) and `max_result_bytes` (default 64 KiB) with truncation flags | oversized output |
| Leakage through errors | Fixed error codes; server error text is never returned, logged or journaled | server error text is never returned, logged or stored (isError, unsent and sent transport failures) |
| Unknown outcome | Journal-before-send, `UNCERTAIN`, read-back recovery, no blind retry | timeout and crash tests |
| Sensitive values in the journal | Approved values to compare are stored as fingerprints (HMAC with a deployment key); secret-looking lookup arguments are refused at load | journal holds fingerprints, not values |
| Restricted-use laundering | Provider policy and provenance, above | policy and provenance tests |

## Known limits and open risks

- **TOCTOU, narrowed not closed.** The pin check is the last step before the send: one `tools/list` on the same connection, then the call, with only the transport between. MCP has no conditional call, so a server that swaps its definition inside that one round trip is caught only on the next call. A refusal at this step is recorded as not sent.
- **Gateway lease.** With an authority ledger configured, the gateway records any handler error on a side-effecting call, including a refusal before send, as an unknown lease. This is conservative and is resolved by recovery.
- **Shared trust domain.** Read-back through the same server is weaker than a native or second-server verifier. Prefer an independent verifier for high-value writes.
- **Second gate.** Stripe's own human-confirmation for writes is an extra server-side gate and is not a substitute for ours.
- **Assumed argument shapes.** The Stripe and QuickBooks example configs use argument shapes that were not checked against the live servers; their policy `uses` are placeholders.
- **Journal contents.** Approved values are fingerprinted (set `journal_key`; without a key it is a salted SHA-256 that binds but does not hide a guessable value). Lookup arguments (ids needed to find the object) stay in clear. A restart with a different key cannot confirm a call, so it stays open for a person.
- **Engine gap found.** `check_export` skips the retention dimension when the request's retention class is `transient`, although the engine's note says exports to a file, dataset or third-party system count as a persistent copy. The gateway export policy therefore does not enforce `retention_persistent_copy`. Reported to the registry maintainers; not worked around here.
- **Not verified live.** Everything above is fixture-tested. Live verification of both demos requires real servers and credentials and is out of scope here.
