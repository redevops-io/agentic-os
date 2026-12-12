# Registry requests from the cross-provider deal-to-cash workflow

These rows were NOT added by the cross-provider branch (it does not edit `connector_capabilities.yaml`, `capabilities.py` or any registry drift test).
Each is requested with `availability: OPT_IN` and `live: NOT_VERIFIED` (no run against a real account). Until they exist, the provider data-use gate
resolves each id to the all-UNKNOWN policy and DENIES it, which is the intended state: the live Stripe charge reader in
`agentic_os/integration/xprov_slots.py` refuses to run.

**APPLIED (2026-12-12).** The four rows are in `agentic_os/integrations/business/connector_capabilities.yaml`
under `stripe`, in the five-field taxonomy: `status: AVAILABLE_UNVERIFIED` (the reader is not covered by the connectors conformance suite),
`availability: OPT_IN`, `live_verification: NOT_VERIFIED`, `minimum_scope_qualification: NOT_QUALIFIED`, `oauth_qualification: NOT_QUALIFIED`
(Stripe uses a restricted key, there is no OAuth path), `commercial_eligibility: UNKNOWN` with a basis, and an `unverified:` text. No change to
`provider_data_use.yaml` was needed: the ids resolve to the Stripe provider-level policy, whose unknown dimensions still deny. So the gate still
refuses the live Stripe reader unless the operator attests the connection AND the unknown dimensions are resolved; nothing was loosened.

Original request, kept for the record: apply them after the capability-registry schema change lands, as `live_verification: NOT_VERIFIED` with an
`unverified:` text saying no live account has exercised it.

| id | provider | description | availability | live |
|---|---|---|---|---|
| `billing.charge.read` | stripe | GET one charge by id (`/v1/charges/{id}`): amount, currency, customer, `metadata` (the `redevops:*` references). Restricted key with Charges read | OPT_IN | NOT_VERIFIED |
| `billing.refund.read` | stripe | GET one refund by id (`/v1/refunds/{id}`): amount, charge. Restricted key with Refunds read | OPT_IN | NOT_VERIFIED |
| `billing.dispute.read` | stripe | GET one dispute by id (`/v1/disputes/{id}`): amount, charge, status. Restricted key with Disputes read | OPT_IN | NOT_VERIFIED |
| `billing.customer.read` | stripe | GET one customer by id (`/v1/customers/{id}`): `metadata` only (the `redevops:company` reference); name and e-mail are not read | OPT_IN | NOT_VERIFIED |

Already registered and used as they are: stripe `billing.payout.read`, `billing.balance_transaction.list`; hubspot `crm.pipeline.read`, `crm.deal.search`,
`crm.deal.read`, `crm.contact.read`, `crm.company.read`; accounting contract ids `billing.invoice.read`, `billing.payment.read`,
`accounting.ledger.read`, `accounting.journal.create` for quickbooks, xero, business_central and erpnext.

Not requested, noted for the registry maintainers:

- The reference ledger (`reference-ledger`) is a test double and has no provider block; it is never a live slot.
- The accounting-contract invoice read has no memo/reference field. Reading `redevops:deal` from a live accounting invoice would need a contract
  extension (and per-backend field mapping), not only a registry row; a `billing.invoice.list` capability would then be requested. Not proposed here.
- HubSpot line item ids are not returned by `HubSpotDealSource` (only count and total), so `redevops:line` is unverified on a live HubSpot read; a
  `crm.line_item.read` id would be requested if the source is extended. Not proposed here.
