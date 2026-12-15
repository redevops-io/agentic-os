# Business Central: technical qualification (2026-12-12)

**Status: FIXTURE-VERIFIED ONLY. No live Business Central environment was available, so nothing here has run against one.**
`BackendHarness.live_verified` is `False`. Do not describe this connector as "verified against Business Central" externally.

Tags: **CONFIRMED** = read on the official Microsoft page named, in this session (2026-12-12). **UNCONFIRMED** = inference, search extract, or not found.

## 1. What is available for free, and the licence position

| Option | Free? | Fact |
|---|---|---|
| Container sandbox (`mcr.microsoft.com/businesscentral`, BcContainerHelper artifacts) | Free locally, Azure VM time if hosted there | CONFIRMED (devenv-sandbox-overview, 2026-02-26): "Locally hosted - free, Azure-hosted - cost incurred". BcContainerHelper is MIT (CONFIRMED, repo page). The image licence text itself sits behind `-accept_eula` and the Docker Hub "License Terms for Business Central Image" link: **not read** (UNCONFIRMED). |
| Free online trial | Yes | CONFIRMED (trial-faq, 2025-10-20): sample data, "lasts as long as you like as long as you keep signing in", unused for 45 days = tenant deleted; 30-day empty-company trial extendable once. **Needs a work or school email; consumer addresses refused; no trial without a Microsoft 365 tenant.** |
| Sandbox environment in a trial tenant | Yes | CONFIRMED (trials-subscriptions): "all customers can use a sandbox, including organizations who have signed up for a trial"; sandboxes hold CRONUS demo data. Trial FAQ: ask the admin to "create a fresh sandbox environment". |
| Partner Sandbox licence | No (paid, MPN ID, 5 users minimum) | CONFIRMED (environment-types, 2026-05-18); price not on the page. Not used. |
| Customer's own sandbox | No cost to us | CONFIRMED: Premium/Essential subscriptions include three sandboxes. Needs the customer's written authorisation. |

Terms that bind use of the APIs: Microsoft APIs Terms of Use, Oct 2025 (CONFIRMED, full text read). Relevant: no performance testing of the service through the API (§3(b)9), minimum data and permissions (§3(b)5), no copies beyond what the application needs (§3(b)4), delete data when the user leaves (§5(c)), no advertising use of API data including derived data (§3(b)12). No AI/ML clause exists; absence is not treated as permission. Whether BC counts as a listed "Microsoft API" (§1(d)) or has Accompanying Terms (§2(a)(2)) is UNCONFIRMED. Declared in `provider_data_use.yaml` as `business_central`, `legal_review: UNREVIEWED`, every AI-related dimension UNKNOWN.

## 2. Can the container run on this Mac? No.

- BC "is available as artifacts for running on Docker on a Windows system" (CONFIRMED, devenv-running-container-development, 2026-04-02). Generic image tags are ltsc2016/2019/2022 (CONFIRMED, repo README); supported hosts are Windows 10/11 Pro/Enterprise/Education and Windows Server 2016-2022 (CONFIRMED). Minimum 6 GB RAM and about 15 GB disk (CONFIRMED).
- This machine: macOS 27 on Apple silicon (arm64). Docker Desktop answers `linux aarch64`; it runs Linux containers only. No hypervisor (Parallels, UTM, VMware) is installed. No source describes a Linux build of the BC server (UNCONFIRMED absence in the system-requirements page).
- A Windows VM on this Mac would be Windows-on-ARM; the BC images are x64 Windows images and Windows containers need a matching host kernel (UNCONFIRMED inference). It would also need a Windows licence (the Windows container EULA requires a licensed Windows host; client hosts are test/development only, CONFIRMED).
- A remote Windows host is the realistic container route. A Windows Server licence or an Azure VM would be a cost.

## 3. Authentication

- BC online: web service access keys (basic auth) have been unsupported since Oct 2022; OAuth only (CONFIRMED, web-services-authentication, 2025-10-03). Unattended access is Entra client credentials with the app registered on BC's "Microsoft Entra Applications" page, application permission `API.ReadWrite.All`, a least-privilege permission set, never SUPER (CONFIRMED, automation-apis-using-s2s-authentication). The same page's comparison table says OAuth "No license required for service-to-service integrations" while basic auth "Always needs a licensed user" (CONFIRMED). This corrects the earlier research note, which left the licence cost of an unattended API identity open; a design partner's Microsoft partner should still confirm for their tenant.
- On-premises / container: `NavUserPassword` plus a web service access key still works (CONFIRMED), over self-signed HTTPS (you must trust the container's certificate).
- Code: SaaS uses `ClientCredentialsAuth`; `BasicAuth` is refused against the Microsoft SaaS host and allowed only for a container.

## 4. Corrections to the earlier research note (`enterprise_integrations_2026-12-12.md`)

- v2.0 **does** have `generalLedgerEntry` (GET only; posting date, document number, account number, description, debit, credit), CONFIRMED (resource page 2026-08-24). A custom API page for G/L entries is **not needed**. Still absent (not found in any v2.0 page read): customer ledger entries, vendor ledger entries, bank ledger entries, bank reconciliation. The AL extension supplies the first and third.
- `journal` has the bound action `post` (`journals({id})/Microsoft.NAV.post`, 204), CONFIRMED. `customerPaymentJournal` lists **no** post action (CONFIRMED absence on its page). Whether `journals({id})/post` posts a cash-receipts batch is the main open technical question (see 7).

## 5. What was built (branch `feat/business-central-qualification`, merged with `feat/excel-erpnext-parity`, `feat/stripe-qbo-integrations`, `feat/provider-policy`)

- `providers/business_central_core.py` (stdlib): exact money, OData filter quoting, same-origin pagination, Entra / basic auth, two-identity clients, clearing-entry flow, payment-application flow.
- `providers/business_central.py`: `IntegrationProvider` (reads via the read-only identity; writes approval-gated; no update/delete/void). Registered in `accounting_contract.BACKEND_MODULES` as `business-central`; passes the shared parity suite.
- `providers/business_central_fake.py`: synthetic stateful fake (labelled as such), with switches for each UNCONFIRMED point.
- `providers/business_central_qualify.py`: the live runner (`probe`, `plan`, `write`).
- `integrations/business_central_al/`: AL source for two read-only API pages (customer ledger, bank ledger), a guarded fallback `post` action limited to batches named `RDO*`, and two permission sets. **Not compiled and not installed** (no AL compiler here).
- Safety properties tested: reader and writer must differ; the reader is never used to write; production environments are refused; posting a journal batch posts every line, so the connector refuses when the batch holds lines that are not its own; interrupted runs resume without duplicating; a write acknowledged but not found in the ledger is a `conflict`, never a success; an overpayment or a non-Open invoice is refused; the wrong payment sign is caught by the independent read-back.

## 6. Test results

`tests/test_integration_business_central.py` 30 passed; `tests/test_payout_reconciliation_parity.py` 35 passed (10 skipped: the ERPNext backend needs the `books` package, not present here, unrelated); `tests/test_provider_data_use.py` 105 passed. Run with `python -m pytest --noconftest` from the worktree because the worktree-bound test environment (`scripts/testenv/make_env.sh`) needs network installs and the git-pinned dependencies.

## 7. What a live run must settle (the UNCONFIRMED list)

1. Does `journals({id})/Microsoft.NAV.post` post a customer-payment (cash receipts) batch, and is the batch `id` the same under `journals` and `customerPaymentJournals`? If not, install the AL fallback and set `BC_PAYMENT_POST_ROUTE=custom`.
2. The sign of `customerPayment.amount` through the API (Microsoft's sample shows a positive 1500). Set `BC_PAYMENT_AMOUNT_SIGN` accordingly; the read-back fails loudly on a wrong sign.
3. Is the debit-positive journal-line convention right through the API, and does `accountNumber` alone set the account?
4. Are `startswith` and `contains` accepted in `$filter` on `generalLedgerEntries`?
5. Do `appliesToDocNo` and `closedByEntryNo` on the customer ledger entry behave as assumed for credit memos and partial applications?
6. G/L entries have no reversal flag in the API: a reversed entry would look like a normal one.
7. The payout tag convention for bank deposits, and the credit-memo link convention (module docstring).

## 8. Steps to turn this into a live qualification (all zero-cost; none has been run)

1. **Decide the environment.** A BC trial needs a work/school email tied to an Entra tenant. Either (a) sign up for the free BC trial at https://dynamics.microsoft.com/business-central/ with an address Microsoft accepts and let Microsoft create the tenant, or (b) use an existing Microsoft 365 tenant. Whether self-service sign-up works for a domain not hosted on Microsoft 365 is UNCONFIRMED. Use a dedicated tenant, not production data.
2. In the BC admin center create a **Sandbox** environment (CRONUS data). Never use `Production`; the code refuses it.
3. In the sandbox: create a general-journal batch named `RDO-CLEARING` (a General template) and, in a cash-receipts template, a batch named `RDO-PAYMENTS`. Create/identify G/L accounts for bank, processor clearing, fees, refund settlement, dispute hold (all different), and note an open sales invoice number.
4. In Entra register **two** applications: `redevops-bc-writer` and `redevops-bc-reader`, each with application permission `API.ReadWrite.All` on Dynamics 365 Business Central and admin consent. In BC "Microsoft Entra Applications": enable both; writer gets `D365 BASIC`, `D365 JOURNALS, POST` (UNCONFIRMED exact name) and `RDO JOURNAL POST`; reader gets `D365 READ` and `RDO LEDGER READ`. **Never SUPER.**
5. Optional but needed for payment search, deposits and credit-held reads: compile `integrations/business_central_al` with VS Code AL (needs a one-time download of the AL extension and symbols, free) and publish it to the sandbox from VS Code. Set `BC_HAS_CUSTOM_API=1`.
6. Put the secrets in your secret store. Export the variable names listed in `providers/business_central.py` (the runner reads the values itself).
7. Run `python -m agentic_os.integration.providers.business_central_qualify probe`. Then `plan --run-id r1 --invoice <open invoice> --amount <minor units>`; read the two fingerprints; export `BC_QUALIFY_APPROVE_JOURNAL`, `BC_QUALIFY_APPROVE_PAYMENT`, `BC_QUALIFY_ALLOW_WRITE=sandbox`; run `write ...`. Keep the JSON report as the evidence and record it with the date; only then flip `live_verified` for this backend.
8. Container route instead (optional): a Windows host (a remote Windows Server or an Azure VM) with Docker for Windows containers and BcContainerHelper, `New-BcContainer -accept_eula -auth UserPassword ...`; use `BC_KIND=container`.
