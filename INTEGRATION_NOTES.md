# Integration notes: integration/all-2026-12-12 (agentic-os)

Built 2026-12-12. Base `integration/recon-demo` (024d67ab: Excel, Graph, ERPNext, accounting contract and parity,
Stripe payouts, QuickBooks, live wiring, runbook; it already carried an EARLIER `feat/provider-policy`). It is 0 commits behind `origin/main` (5c76a698, as last fetched
into this checkout). Merged in this order, each with `--no-ff`:

1. `feat/provider-policy` (d88b228c): retention-export fix and two condition names. No conflict.
2. `feat/shopify-readonly` (518fde26)
3. `feat/xero-integration` (264bd685)
4. `feat/hubspot-deal-to-cash` (2c662681)
5. `feat/business-central-qualification` (e1865d30)
6. `feat/governed-mcp-bridge` (5dfa71e6). Merged cleanly (it had merged the earlier policy commit 0bb8d2b9, which recon-demo already contains).

## Conflicts and how each was resolved (all additive)

| Merge | File | Conflict | Resolution |
|---|---|---|---|
| shopify | `agentic_os/integration/providers/__init__.py` | import list and `__all__` (recon-demo adds QuickBooks and Stripe payouts, Shopify adds `ShopifyPayoutsProvider`) | all providers imported and exported, alphabetical by module |
| shopify | `agentic_os/integrations/live.py` | recon-demo split the builders into `_core_builders` + `_quickbooks_builder` (optional when the installed connectors release predates it); Shopify inlined an optional `ShopifyAdapter` import and `**builders` in the big dict; both added an env-var row | kept recon-demo's structure; moved Shopify into its own `_shopify_builder` (same optional-import behaviour, same constructor arguments, `SHOPIFY_SHOP` from the environment); both `PROVIDER_TOKEN_ENV` rows kept |
| xero | `providers/__init__.py` | same list | added `XeroIntegrationProvider` |
| xero | `connector_capabilities.yaml` | `unsupported_priority_providers`: each side removed the providers IT implements and kept the others (recon-demo/Shopify removed `microsoft_graph`, `quickbooks`, `shopify` and kept `xero`; Xero removed `xero` and kept the other three) | removed all four (each now has a provider block); no provider is both supported and listed unsupported |
| hubspot | `integrations/business/capabilities.py` | `ConnectorCapability` gained `live_verification: str` on the Shopify side and `live: bool` + `unverified: str` on the HubSpot side, and both parse them | kept both at merge time; unified afterwards (see "Capability qualification taxonomy" below) |
| business-central | `integration/accounting_contract.py` | `BACKEND_MODULES` tuple: Xero added a row, Business Central added a row at the same spot | both rows, before `reference-ledger` |

Auto-merged without conflict but worth knowing: `connector_capabilities.yaml` (Shopify, Xero, HubSpot blocks), `provider_data_use.yaml` (Shopify, Xero, HubSpot, Business Central blocks and aliases), `docs/PROVIDER_DATA_USE_POLICY.md`, `tests/test_provider_data_use.py`, `tests/test_integration_business.py`.

## Changes made after the merges (not conflicts: integration fallout)

1. **`tests/test_governed_mcp_config.py` failed after the merge.** The bridge branch asserted that `stripe/billing.payout.read` is NOT in the shared registry; the Stripe-payouts work (already in recon-demo) registered it. And the bridge's example configs used capability names the registry does not know (`billing.stripe.read`, `billing.stripe.refund.create`, `accounting.company.read`, `accounting.report.read`, `accounting.invoice.create`), so every example tool was denied as `policy_unknown`.
   - `examples/governed_mcp/stripe.mcp.yaml` now names `billing.payout.read` (read tool) and `billing.refund.execute` (write tool), both registered.
   - `connector_capabilities.yaml`: three MCP-ONLY QuickBooks rows (`accounting.company.read`, `accounting.report.read`, `accounting.invoice.create`) registered as `AVAILABLE_UNVERIFIED` with an `unverified:` text saying no adapter implements them and Intuit's MCP server was never exercised. `provider_data_use.yaml`: a QuickBooks capability block adds `human_approved` to `accounting.invoice.create` (tightening only).
   - The tests now assert the honest state: every example capability RESOLVES under the registry, none permits operational use or training, and the Stripe call is refused with `use_not_permitted` (agent registration on the MCP channel is not recorded as done), not `policy_unknown`.
2. **Xero and Business Central contract ids were not declared.** Their providers expose the accounting-contract ids (`accounting.ledger.read`, `billing.invoice.read`, `billing.payment.read`; Business Central also `accounting.journal.create`) which the registry did not know, so every gate would have denied them. Added the three Xero rows to its provider block; added a `business_central` provider block (contract-verified, `live_verification: NOT_VERIFIED`) and a capability block making `accounting.journal.create` approval-gated. `tests/test_provider_data_use.py` no longer lists `business_central` as "planned ahead of an adapter".
3. `tests/test_reconciliation_provider_policy.py` now also covers Xero, Shopify, Business Central and HubSpot, and its "a capability block only tightens its provider" assertion compares value, conditions and retention limit instead of the whole `DimensionPolicy`: `stricter()` concatenates clause text, so any capability block that cites its own clause (Xero's and the new QuickBooks and Business Central ones) can never compare equal as a whole. Strictness is unchanged; only provenance text is ignored.

## Pins (verified)

- Engine file `agentic_os/integrations/business/data_use.py` is byte-identical to context-runtime's `context_runtime/policy/data_use.py` in the sibling integration worktree, sha256 `c1208edaa9c4f3e7c2fc48044970c87e8c872a0ed2ccf3fa5b838be905864fcb`; `ENGINE_SHA256` in `tests/test_provider_data_use.py` matches and the test passes. No branch touched the engine after `d88b228c`.
- `CORE_SHA256` pins (`tests/fixtures/stripe_qbo`, `shopify`, `xero`) match both this worktree's core files and the copies in the redevops-connectors integration worktree (`quickbooks_core`, `stripe_balance_core`, `shopify_payments_core`, `xero_core`). Business Central's core has no sibling copy and no pin.

## Capability qualification taxonomy (resolved after the HubSpot qualification pass, 2026-12-12)

The two marker styles are now one schema (header of `connector_capabilities.yaml`; enforced for EVERY provider by
`tests/test_integration_business.py::test_the_qualification_taxonomy_is_enforced_for_every_provider_and_every_capability`). Five independent fields:
`live_verification` (NOT_VERIFIED | VERIFIED, VERIFIED needs an evidence file naming the capability, a date and the scope of the claim),
`minimum_scope_qualification`, `oauth_qualification`, `commercial_eligibility` (UNKNOWN | ELIGIBLE | BLOCKED, with a basis) and `availability`
(DEFAULT | OPT_IN | DISABLED). `status` keeps its old meaning (the contract tier). The bare `live_verification: NOT_VERIFIED` rows (Shopify, Business
Central) and rows that say nothing read exactly as before; the boolean `live:` and the AVAILABLE_UNVERIFIED-because-unqualified-scope pattern are
retired (`live:` is rejected by the loader). `ConnectorCapability.usable` is now `status VERIFIED and availability DEFAULT and not BLOCKED`;
`permitted(opted_in=...)` is what the HubSpot source and executor ask. Other things kept: QuickBooks and Xero still have two id families (entity ids
and accounting-contract ids); the HubSpot runbook is `docs/connectors/hubspot-deal-to-cash.md`.

## Not done / gaps

- `pyproject.toml` pins `redevops-connectors` d6c7fb6d (main after #29) and `context-runtime` c72dc90a (main after #134, reports 0.7.3) as INTERIM commit pins (`unreleased` in `packaging/git-pins.json`; `RELEASE_PINS=1` refuses them; no tag was created). `uv.lock` and `integrations/voice-pipecat/uv.lock` follow them. They move to release tags before any release or installer (see `packaging/PINS.md`). Both have since moved to release tags (2026-12-15): context-runtime v0.7.4, redevops-connectors v0.1.2.
- No live wiring for Xero or Business Central in `live.py` / `hosted_oauth.py` (Shopify has a token row but no hosted OAuth entry).

## Verification (what was run, and what that cannot show)

Environment: `scripts/testenv/make_env.sh` bound to this worktree (Python 3.12.16, constraints from `uv.lock`) with `--side-deps` built from the three pinned public repos
(runtime-contracts v0.3.20, discovery-runtime v0.1.31, knowledge-frontier v0.2.1, installed with `pip install --no-deps --target`). `redevops-connectors` and `context-runtime` were
then installed EDITABLE (`--no-deps`) from the sibling integration worktrees, because the pyproject pins at the time (connectors v0.1.1, context-runtime v0.7.2) did not contain the work (the pins now name the merged commits);
`openpyxl` 3.1.5 (the `excel` extra) was added. Tests ran through `run_tests.sh` with `-o pythonpath=". apps"` (the ini option, not `PYTHONPATH`) so the ERPNext `books` app imports.

Passed: parity 55 (ERPNext, QuickBooks, Xero, Business Central and the reference ledger: 7 core cases each, same assertions); erpnext 42; quickbooks 56; stripe payouts 27; live wiring 23;
shopify 61; xero 60; hubspot 53; business central 30; excel 28; graph/microsoft 68; data-use + registry drift 261; governed MCP 117; edition boundary and connectors-removal files together 10; docs_check 0 problems.
286 test files touching the changed modules: 5,791 passed, 255 skipped, 3 xfailed after the two fixes above (the run before them had the two failures named above). Baseline `origin/main` (5c76a698), same files that exist there: 4,956 passed, 254 skipped, 3 xfailed, 0 failed.

Cannot be shown by this: any behaviour against a real provider (every adapter and provider is fixture/fake-verified), LibreOffice recalculation (`soffice` is not installed: one Excel test skipped),
live ERPNext (two tests skipped), the 3 governed-MCP tests that need the real stdio/http client, a full 910-file run of the suite (a full run was abandoned at about 9% because of its length;
only the affected files were run), and the connectors-dependent tests on the baseline (its venv has no `redevops-connectors`, so they skip there).

## HubSpot user-level authorization (2026-12-12)

New in `agentic_os/integrations/business/`: `hubspot_authz.py` (authorization mode x workload gate, effective principal), `hubspot_principal_store.py`
(principal-scoped cache/context/derived/receipts), `hubspot_lifecycle.py` (disconnect journal and deletion receipt), `hubspot_wiring.py` (glue to the
connectors OAuth client; optional import). Changed: `deal_to_cash_run.py`, `deal_to_cash_journal.py` (principal, mode and agent recorded),
`governed_mcp/bridge.py` (additive: `CallContext.agent`, `McpReceipt.agent`, `principal_bound` servers). The pinned `data_use.py` was not touched; the
principal and mode ride in label `via` hops. Requires the connectors change that adds `providers/hubspot_auth.py` and `hubspot_fake.py` (redevops-connectors PR #30). Registry:
HubSpot rows unchanged (`commercial_eligibility` UNKNOWN, `oauth_qualification` / `minimum_scope_qualification` NOT_QUALIFIED); only comments in
`connector_capabilities.yaml` and `provider_data_use.yaml` changed. Tests: `tests/test_hubspot_user_level_auth.py` (skips without that connectors change).
