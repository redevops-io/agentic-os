# Deal-to-cash across providers: HubSpot + Stripe + an accounting backend

Status: **FIXTURE evidence only for everything except HubSpot's own read and write-back paths, which were run once against a HubSpot
developer test account (2026-12-12).** The cross-provider workflow itself (the identity layer, the scenarios, the approval binding, the replay rule)
has never run against a live Stripe, QuickBooks, Xero, Business Central or ERPNext account, and no live end-to-end run of the whole chain exists.
**A green fixture result is not evidence of live behaviour**: the doubles encode what each connector's author believes the service does.

Code: `agentic_os/integrations/business/xprov_identity.py` (identity), `agentic_os/integration/experiments/deal_to_cash_xprov.py` (the Mission entry and
the runner), `agentic_os/integration/xprov_slots.py` (swappable slots, the data-use gate around live ones), `agentic_os/integration/xprov_world.py`
(the synthetic world and the scenarios), `tests/test_deal_to_cash_xprov.py`.

## 1. What it is (and is not)

A thin identity layer and a Mission entry in front of engines that already exist. It does not orchestrate HubSpot a second time and it does not
reconcile money a second time:

| Step | Reused, unchanged |
|---|---|
| HubSpot read, canonical `Deal` / `Contact`, write-back proposals | `deal_to_cash.reconcile_deals`, `propose_writebacks`, `HubSpotDealSource` (execution of a write-back stays with the existing `DealToCashExecutor`; this entry only proposes) |
| Stripe payout lines (charge, fee, refund, dispute) | the `StripePayoutsProvider` shape; the engine's `reconcile` rebuilds the net |
| Posting and read-back | `run_payout_reconciliation` (variance exception, one balanced clearing entry, obligation read-back, receipt) through the accounting contract of the parity harness |
| Receipts | `to_action_receipt` (canonical `ActionReceipt` + `VerificationState`) plus the engine's `IntegrationReceipt` |
| Provider data-use policy | `DataUseGate` (`check_invoke`, `check_export`) around every live call |

The one thing added is **identity**: which HubSpot record is which Stripe record is which accounting record.

## 2. Identity: explicit references, fail-closed

Keys (`xprov_identity.parse_tags`): `redevops:deal=<HubSpot deal id>`, `redevops:line=<line item id>`, `redevops:invoice=<accounting DocNumber>`,
`redevops:company=<HubSpot company id>`. They are read from a Stripe `metadata` mapping (keys `redevops:deal` or `redevops_deal`), from an accounting
memo / private note / reference text (`redevops:deal=501;`), and, for the deal only, from the legacy `hubspot:deal:<id>` / `HS-DEAL-<id>` forms the
Mission already reads. Several values are separated by `|`.

Rules:

1. A link exists only where an explicit reference makes it. Amounts, currencies and dates are corroboration: they can name a look-alike in an exception
   (`UNLINKED_CHARGE`, `UNCONFIRMED_CANDIDATE`) and expose a disagreement (`AMOUNT_MISMATCH`), never create a link.
2. Two candidates, a record naming two deals, an explicit reference to something absent, or two explicit sources that disagree is an **exception**
   (`DUPLICATE_ACCOUNTING_INVOICE`, `DUPLICATE_CHARGE`, `AMBIGUOUS_REF`, `ORPHAN_REF`, `LINK_CONFLICT`, ...). None is picked.
3. Billing is per deal or per line item. A deal billed both ways (`AMBIGUOUS_SCOPE`) or a line billed twice is an exception.
4. A refund or dispute belongs to the deal of its charge; it settles against the invoice the charge resolved to. A refund with no resolved invoice is
   refused by the accounting contract (R6b), never guessed.
5. Blocking exceptions on any deal a payout touches block the post of the whole payout (the clearing entry is one atomic net deposit). Informational
   states the books explain (`REFUNDED`, `DISPUTE_OPEN`, `PARTIAL_PAYMENT`, `NO_PROCESSOR_EVIDENCE`) do not block.

Limit, stated plainly: the accounting contract's invoice read has no memo field, so a deal reference written in an accounting invoice is visible to this
workflow only where the backend can list memos. The fixtures expose a register (`World.register`); a live backend returns `register_available=False`
and the report says that duplicates nothing names cannot then be detected. Due dates are also not in the contract, so overdue ageing is not computed
from the accounting side.

## 3. The Mission and its approval binding

`investigate(slots, today=...)` reads and decides; it writes nothing. `propose_clearing` is part of it: the proposal's **content digest** covers each deal's
own digest (it changes when the CRM record does), the linked invoices and charges, refunds and disputes, the entry lines, and the blocking set.

`execute_clearing(slots, proposal, approval, journal=...)`:

1. refuses without an approval naming a person for that exact digest (`REFUSED_NO_APPROVAL`);
2. refuses a blocked proposal (`REFUSED_BLOCKED`);
3. a key already in the journal is never written again: it is read back (`DUPLICATE_SUPPRESSED`, `REPLAY_VERIFIED`) or held (`UNCERTAIN_HELD`);
4. re-reads everything; if the digest is not the approved one, nothing is written (`REFUSED_STALE_APPROVAL`, naming the deals whose evidence changed);
5. journals STARTED, makes one engine call, then reads the entry back independently and compares its lines with the approved ones
   (`EXECUTED_VERIFIED`, else `REFUTED`/`UNCERTAIN_HELD`).

A timeout or crash after the request may have been sent is `UNCERTAIN_HELD`: a replay reads the ledger and never writes again. If the read finds the
entry as approved it reports `REPLAY_VERIFIED`; if not, it stays held for a person. Whether to retry a write that provably did not land is a human
decision this entry does not automate. Live writes run under `ApprovalGate`: the real provider's own approval callback answers yes only inside the
verified approval.

## 4. Scenarios (each a test, over every accounting backend)

| Scenario | Expected result |
|---|---|
| `baseline` | refund 250.00 (invoice B) and dispute hold 180.00 (invoice C) reduce the net: 10,000.00 - fees 329.30 - 250.00 - 180.00 = 9,240.70, difference 759.30; one balanced entry, read back; B outstanding -250.00 to 0.00, C unchanged and paid |
| `clean_paid_deal` | no exception; posts; deal proposed `paid` |
| `partially_paid` | `PARTIAL_PAYMENT` (informational); receivable stays open (2,200.00); the payout still posts |
| `overpayment` | `OVERPAYMENT`; blocked; nothing posted |
| `duplicate_accounting_invoice` | `DUPLICATE_ACCOUNTING_INVOICE` naming both; neither chosen; blocked |
| `duplicate_stripe_charge` | `DUPLICATE_CHARGE` naming both; blocked |
| `mismatched_amounts` | `AMOUNT_MISMATCH` listing deal vs line items vs invoice vs charge; blocked |
| `currency_mismatch` | `CURRENCY_MISMATCH`; amounts not compared; blocked |
| `missing_stripe_charge` | `NO_PROCESSOR_EVIDENCE` (invoice paid in the books, no charge); other deals post |
| `missing_accounting_invoice` | `MISSING_ACCOUNTING_INVOICE` (money received, nothing billed); blocked |
| `missing_hubspot_deal` | `ORPHAN_REF` for the charge and the invoice; blocked |
| `unlinked_charge` | `UNLINKED_CHARGE` naming the look-alike deal; no link made; blocked |
| `link_conflict` | `LINK_CONFLICT` (charge and invoice name different deals); blocked |
| `ambiguous_ref` | `AMBIGUOUS_REF` (a charge naming two deals); links to neither; blocked |
| `customer_conflict` | `CUSTOMER_CONFLICT` (Stripe customer belongs to another company); blocked |
| `per_line_billing` / `per_line_duplicate` | linked by line item; a second invoice for one line is `DUPLICATE_ACCOUNTING_INVOICE` |
| `payout_short_deposit` | engine variance (bank 1.37 short); no entry; blocked |

Also tested: no approval, wrong digest and blank approver are refused; a deal edited after approval voids the approval; new evidence after approval voids it;
replay after success sends no second write; an uncertain write that landed is confirmed by reading; one that did not land is held, never retried; the
journal survives a restart. Parity: for every scenario the verdicts, exceptions, proposals, entry lines, outcome and each backend's own ledger are identical
to the reference ledger's, for ERPNext, QuickBooks, Xero, Business Central and the reference ledger.

## 5. Provider slots: FIXTURE vs LIVE-CAPABLE vs LIVE-VERIFIED

| Slot | Fixture (default) | Live path | Level today |
|---|---|---|---|
| HubSpot | synthetic deals 501/502/503 normalised by the real normalizers | `HubSpotDealSource` through the connectors adapter; token from `HUBSPOT_ACCESS_TOKEN` or `HUBSPOT_SERVICE_KEY`; portal checked first | **LIVE-VERIFIED** for the read paths and the approved deal-property write, on the configured developer test account (DEVELOPER_TEST) only, 2026-12-12 ([evidence](hubspot-live-evidence-2026-12-12.md)). Not a customer tenant; not the OAuth path; this workflow's cross-provider run was not part of it |
| Stripe | in-memory payout and charge records | `StripePayoutsProvider` (payout and balance lines) plus a GET-only charge/refund/dispute/customer reader; `STRIPE_API_KEY` | **LIVE-CAPABLE**, never run. The charge reader needs registry rows that do not exist ([requests](xprovider-registry-requests.md)), so the data-use gate denies it |
| QuickBooks | fake of Intuit's documented protocol | `QuickBooksIntegrationProvider.from_env`; `QUICKBOOKS_*` | **LIVE-CAPABLE**, never run (fixture only) |
| Xero | fake | `XeroIntegrationProvider.from_env`; `XERO_*` | **LIVE-CAPABLE**, never run; no hosted OAuth wiring |
| Business Central | fake | `BusinessCentralIntegrationProvider.from_env`; `BC_*` | **LIVE-CAPABLE**, never run |
| ERPNext | fake Frappe | `ErpnextAccountingProvider` + the governed books poster; `ERPNEXT_URL`, `ERPNEXT_API_KEY`, `ERPNEXT_API_SECRET`, `BOOKS_PAYOUT_ACCOUNTS` | **LIVE-CAPABLE**, never run |
| Reference ledger | in-memory executable specification | none | **FIXTURE** only |

Excel is not a slot: the workbook connector writes the working paper from a payout (runbook step 3); it is not an accounting backend of the parity harness,
so this workflow does not sweep it.

### Swapping a fixture for a live connection

`build_slots(mode=..., backend=..., env=...)` is the one place. `fixture` (default) uses the synthetic world; `live` builds every slot from the environment and
**never falls back**: a missing credential is an error naming the variables (not their values); `auto` goes live per slot where that slot's credentials exist.

```bash
python -m agentic_os.integration.experiments.deal_to_cash_xprov --fixture --backend quickbooks --scenario baseline
python -m agentic_os.integration.experiments.deal_to_cash_xprov --auto --backend quickbooks
python -m agentic_os.integration.experiments.deal_to_cash_xprov --live-slot hubspot --close-from 2026-01-01 --close-to 2026-12-12 --attest-authorised-connection
```

A live run **always** goes through `GatedProvider`: each call first asks `DataUseGate.check_invoke`, the clearing write also `check_export`; a denial
raises before anything is sent. Today the registry denies Stripe (metering UNKNOWN, charge capabilities unregistered), QuickBooks and Business Central
(agent registration UNKNOWN), and Xero (provider-use-case approval unmet); HubSpot (with the attestation below) and ERPNext are allowed. A fixture run prints what the gate would say. The gate is not to be loosened to
make a live run pass: the registry rows have to be resolved on legal review. `--attest-authorised-connection` is the operator's statement that the connected
accounts are their own (`customer_authorised_connection`). A live run prints counts and codes only, never record content or tokens, and executes a write
only with both `--approver` and `--approve-digest` copied from a dry run.

### Read-only live dry run on the HubSpot developer test account

The token is supplied by reference at run time (from your secret store) and never printed. The allowed portal is configuration, with no default:
`REDEVOPS_HUBSPOT_ALLOWED_PORTAL` names the developer test portal id (unset means the live slot refuses to run) and
`REDEVOPS_HUBSPOT_FORBIDDEN_PORTALS` (comma-separated) lists portal ids that are refused outright.

```bash
export REDEVOPS_HUBSPOT_ALLOWED_PORTAL="<developer test portal id>"
export REDEVOPS_HUBSPOT_FORBIDDEN_PORTALS="<comma-separated portal ids to refuse>"
export HUBSPOT_SERVICE_KEY="<developer test account service key, from your secret store>"
python -m agentic_os.integration.experiments.deal_to_cash_xprov --live-slot hubspot --attest-authorised-connection \
  --close-from 2026-01-01 --close-to 2026-12-31 --today 2026-12-12
```

The slot calls `GET /account-info/v3/details` first and aborts unless the portal is the configured one and its account type is `DEVELOPER_TEST` (any portal in
`REDEVOPS_HUBSPOT_FORBIDDEN_PORTALS` is refused by id). Only read capabilities are invoked. Run once on 2026-12-12: the portal check passed, the four closed-won deals in the window were read and nothing was written (no write capability is invoked on this path). The Stripe and accounting slots in that run are fixtures of an unrelated synthetic world, so the cross-provider
result is meaningless by design; it shows only that the HubSpot slot reads and normalises the test account's deals.

## 6. What this does not show

Nothing here shows how Stripe, QuickBooks, Xero, Business Central or ERPNext respond live, whether `redevops:deal` survives a real invoice sync, whether a
real accounting system exposes memos to list, what a real provider does on a lost reply, or that any data-use row will be approved. The accounting policy
behind the clearing entry is the authors' proposal and needs an accountant's review ([runbook](../RECONCILIATION_DEMO_RUNBOOK.md)). HubSpot data is never fed
to ranking or learning: arithmetic ordering only ([HubSpot runbook](hubspot-deal-to-cash.md)).
