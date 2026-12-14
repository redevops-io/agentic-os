# Stripe payouts and QuickBooks Online: status, live-verification runbook, data handling

## Status: contract-tested against synthetic fixtures; a limited set of read and seeding steps has run live against the sandboxes (see the Run log)

| Piece | Where | What has run | What has NOT |
|---|---|---|---|
| Stripe payout / balance-transaction reads (`billing.payout.read`, `billing.balance_transaction.list`) | `agentic_os/integration/providers/stripe_payouts.py` (+ `stripe_balance_core.py`) | `tests/test_integration_stripe_payouts.py` against a stateful fake and synthetic fixtures | payout reads: no automatic payout exists yet. Account-level balance-transaction reads ran live, see the Run log |
| QuickBooks Online reads (Invoice, Payment, Deposit, Account, JournalEntry, CreditMemo, RefundReceipt, Customer) and the one approval-gated write (`accounting.journal_entry.create`, tier 3) | `agentic_os/integration/providers/quickbooks.py` (+ `quickbooks_core.py`) | `tests/test_integration_quickbooks.py`, and the shared accounting parity suite `tests/test_payout_reconciliation_parity.py` through `parity_backend()` | a clearing-entry write (none has been made against the sandbox). Connect, account creation, seeding and reads ran live, see the Run log |
| Capability rows | `agentic_os/integrations/business/connector_capabilities.yaml` | `tests/test_integration_business.py` | nothing is marked `VERIFIED/live` |

Every fixture and fake is **synthetic**: invented values written from the public API documentation, labelled as such, holding no data
from any real account. The fakes enforce the documented protocol rules the providers must honour (Intuit refresh-token rotation,
Basic client auth at the token endpoint, a pinned `minorversion`, `requestid` replay, DocNumber uniqueness, Stripe cursor pagination
and GET-only), so a passing test means "the code honours those rules", not "Stripe and Intuit behave this way today".

The same adapters exist for the connectors library (`redevops-connectors`, `QuickBooksAdapter`, `StripeAdapter`). The shared core files
(`stripe_balance_core.py`, `quickbooks_core.py`) are byte-identical copies, pinned by sha256 in both repositories
(`tests/fixtures/stripe_qbo/CORE_SHA256` here, `fixtures/CORE_SHA256` there). They converge to a single import once a connectors
release carries them (this repository pins v0.1.1).

## What the QuickBooks write does

One thing: the balanced clearing entry the accounting contract (`accounting_contract.py`, policy v1) prescribes for a reconciled payout.

    Dr bank (net)                          Cr processor clearing (gross charges)
    Dr processor fees (one line per fee)
    Dr refund settlement (per refund; names its invoice)
    Dr dispute hold (per dispute; an open ASSET item, never a write-off)
    Dr/Cr adjustment suspense (only if the payout carries an adjustment)

It is refused unless an approval covers exactly these lines for exactly this payout (`approval(action, fingerprint) -> bool`; the
default denies everything). It is idempotent in three layers (deterministic DocNumber `RDO-<hash>` looked up before and after,
`requestid` on the POST, an approval bound to a fingerprint of the lines), and after the write the entry is read back by **querying
it** and compared line by line. A refund line that names no invoice is refused. There is no update, delete, void or write-off path.
Arithmetic is exact (`Decimal` end to end, integer minor units at the boundary, a third decimal is refused, never rounded).

### Known gaps

* **Stripe does not name the QuickBooks invoice.** A balance transaction carries no accounting document, so the provider emits no
  `invoice_ref`, and the contract refuses a refund it cannot settle against an invoice. `StripePayoutsProvider(invoice_refs={...})`
  accepts the link (charge / refund / dispute source id -> invoice DocNumber) from whatever creates the invoices. For a first live
  demo the operator supplies this mapping; a real deployment needs an invoice sync or Stripe metadata carrying the number.
* **Three conventions need confirming in a live company** (QuickBooks has no native field for them): a deposit that belongs to a
  payout carries `redevops:payout=<po_...>;` in its PrivateNote; a credit memo raised for an invoice's refund carries
  `redevops:credit-for=<DocNumber>;`; the invoice's net outstanding is a *derived* view (QuickBooks has no API to link a journal line
  to a credit memo).
* **DocNumber on a JournalEntry may be ignored** by QuickBooks when the company setting "Custom transaction numbers" is off. The
  re-run guard then falls back on the `requestid` replay and the PrivateNote tag. Confirm (step 6 below).
* `hosted_oauth.py` is not extended for QuickBooks (it needs `realmId` forwarded from the redirect and Basic client auth). The
  `live.py` builder is not wired. Both wait for the connectors release.

## Actual-sandbox demo: connect, seed, and what is verified

The 329.30 / 9,240.70 set below is the engine's unit-test fixture and is unchanged. The demo uses Stripe's **actual** test-sandbox
figures (see `docs/RECONCILIATION_DEMO_RUNBOOK.md`): gross 10,000.00, card fees 291.20, refund 250.00, dispute 180.00, dispute fee 15.00,
**expected payout (unverified) 9,263.80**. It stays unverified until an automatic `po_` is read back from Stripe.

### Connecting QuickBooks (sandbox)

`python -m agentic_os.integrations.quickbooks_connect` runs the existing connectors OAuth flow with a loopback listener as transport:
it prints the authorization URL, opens the browser, captures the callback, exchanges the code, and **persists the rotated refresh
token before anything else**. It then calls CompanyInfo and fails closed unless the company is a sandbox. Register this exact
redirect URI under the app's Development settings in the Intuit developer portal: `http://localhost:8976/callback`. Before the browser opens, the
command probes the authorization URL once; an explicit invalid-redirect-URI answer stops the run with a report (no retry). Observed 2026-12-13: for a signed-out client Intuit answers with
a redirect to its sign-in page and does not validate the redirect URI until after sign-in, so the probe is usually inconclusive and the browser
step is the real test; if the callback never arrives within the timeout the run reports instead of retrying.

* Client pair: `QUICKBOOKS_CLIENT_ID` / `QUICKBOOKS_CLIENT_SECRET`, or the aliases `INTUIT_CLIENT_ID` / `INTUIT_CLIENT_SECRET`. Nothing is
  renamed or duplicated in the secret store.
* Storage: since 2026-12-13 the refresh token lives in the existing Vault secret `vibexgen/data/intuit-test` (see "Token management" below),
  and the QuickBooks tooling uses it **by default on the owner's Mac**: the non-secret config file
  `~/.config/redevops/quickbooks-sandbox-config.json` (`QUICKBOOKS_CONFIG_PATH`) carries `token_store: "vault"`, `vault_addr` (the tunnel,
  no secret) and `vault_path`, and also the realm id and the six account ids. Environment variables still win (`QUICKBOOKS_TOKEN_STORE=file`
  returns to the local file). A **first-time connect** still writes the grant to an owner-only file first (0600 in a 0700 directory,
  `QUICKBOOKS_TOKEN_STORE_PATH`, default `~/.config/redevops/quickbooks-sandbox-token.json`) so nothing is lost before it is durable; then run
  `python -m agentic_os.integration.providers.quickbooks_token_coord migrate --remove-local` (verifies by digest, then deletes the file).
  With no config file and no environment the code falls back to the local file, so a fresh checkout works without Vault.
* **Vault finding (superseded).** The Mac's `vcred` token has the read-only `vcred-read` policy, so the first attempt could not write; a
  separate AppRole `intuit-token-rotator` (read + patch on that one path) now does, see below. For customers the hosted flow's Vault-backed
  store remains the intended home.
* The six roles are bank, clearing, fees, refunds, dispute hold, adjustment. The tool discovers existing accounts, creates only the
  missing ones (preview unless `--create-accounts`), and records the ids as non-secret config. Account-type conventions (refund
  settlement as the company's Accounts Receivable account; dispute hold as an Other Current Asset) are unverified against real Intuit
  behaviour until the run log below says otherwise.

### Seeding the books

`quickbooks_seed books` is a dry run by default; `--apply` writes. It refuses `QUICKBOOKS_ENVIRONMENT` other than `sandbox`, is idempotent
(re-running finds existing documents by DocNumber), and creates one customer, `SYN-INV-A/B/C`, and a credit memo tagged
`redevops:credit-for=SYN-INV-B;`. `quickbooks_seed deposit` requires a `--payout-id po_...` and is separate on purpose.

Known caveat: a bank deposit and the clearing entry both debit the bank account for the payout; recording both double-counts it. Choose
one bank-side record for a given payout.

### Stripe key: the narrow `sk_test_` opt-in

`StripePayoutsProvider` still refuses any `sk_` key by default (`stripe_payouts.py`; unchanged). The sandbox's existing key is a full
`sk_test_` key, so the owner directed an explicit opt-in rather than a new credential:

* Off by default. Constructor `allow_test_secret_key=True`, or `STRIPE_ALLOW_TEST_SECRET_KEY=1` through `live_reconciliation_providers`.
* Accepts **only** keys starting `sk_test_`. `sk_live_` and every other `sk_` key stay refused. The opt-in does not change the `rk_` rule.
* The first request is `GET /v1/balance` and must answer `livemode: false` (exactly false; true, missing or an error refuses, with no other
  call made). It is re-proven before any later call until it has passed once.
* Reads only: GET is the only method the provider has. Every run records a warning (provider `.warnings`, printed in the demo's evidence
  and receipt sections): a full-access test key is in use, livemode=false was confirmed, prefer an `rk_test_` key.
* Tested offline (`tests/test_stripe_sandbox_actual_scenario.py`): a live key, `livemode` true/missing/non-boolean, the flag off or unset,
  wrong prefixes. Not yet exercised against api.stripe.com.

### Token management: concurrent refresh and Vault

Intuit rotates the refresh token on every refresh, so two processes sharing one token must not both refresh from the same old token
(the later answer would overwrite the earlier one and one process would hold a dead token). `quickbooks_core` is byte-pinned and
unchanged; `agentic_os/integration/providers/quickbooks_token_coord.py` wraps it:

* The refresh runs under a lock (`flock` on `<token file>.lock`; for Vault a lease key inside the secret, taken with KV v2 `cas`).
* The record carries a sequence number; a save is a compare-and-swap, so a save based on a stale read raises and never overwrites a
  newer record. After taking the lock the manager re-reads: if another process already rotated the token, it **adopts** that token
  instead of refreshing again.
* The previous record is kept until the new one is durable (atomic replace; one KV PATCH). Each record keeps `previous_refresh_token`. If
  the save fails, the rotated record is held in memory and in a 0600 recovery file (`<token file>.pending`), stored first on the next
  call, and dropped if the store already holds something newer. A crash between Intuit's answer and the save leaves the old record
  untouched; whether Intuit still honours the previous refresh token after a rotation is **not verified**, so in that window the
  failure is loud (`auth_revoked`: run the connect step again) and never silent.
* Tests (`tests/test_quickbooks_token_coord.py`): two and six concurrent refreshers against a fake token endpoint produce one rotation;
  the unpatched manager provably breaks; stale CAS; crash before the save, with and without a grace period at the endpoint; failed save
  plus recovery file; Vault PATCH-only (no whole-secret replace, client pair preserved), lease, 403 without leaking a token.

**Vault (live since 2026-12-13; the owner ran the block below once).** The target is the existing secret
`vibexgen/data/intuit-test`, which already holds `INTUIT_CLIENT_ID` / `INTUIT_CLIENT_SECRET`. The token record goes in extra keys
(`QUICKBOOKS_TOKEN_RECORD`, `QUICKBOOKS_TOKEN_LEASE`) by KV v2 PATCH (`application/merge-patch+json`), so the client pair is preserved.

*Minimum permissions, derived from the calls the store makes:* `read` on `vibexgen/data/intuit-test` (GET; the version used for `cas` comes
back in this response) and `patch` on the same path (PATCH with `options.cas`). Nothing else: no `create`/`update` (a POST could replace the
whole secret; PATCH cannot), no `delete`, no metadata capability, no other path. Token renewal and `sys/capabilities-self` come with the
`default` policy. Vault ACLs cannot scope `patch` to individual keys, so this identity could also overwrite the client secret key; storing the
token record in a sibling secret would remove that, at the cost of not reusing the existing path. Needs Vault 1.9 or newer (KV v2 PATCH).

*Identity:* a separate AppRole `intuit-token-rotator` (short-lived tokens, 15 min), leaving the Mac's read-only `vcred-read` identity as it is.
Its `role_id` and `secret_id` are delivered straight into the Mac's Keychain by the owner's own commands (never printed, never in a file or in
argv); the code reads them with the OS asking first. Nothing administrative is stored anywhere: the admin token is typed at a hidden prompt,
travels over stdin only, and is unset afterwards. Run this block once, on the Mac (do not run it through an agent):

    # --- 1. create the policy, the AppRole and the two credentials; the admin token is typed here and never written down ---
    VK='kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml -n vault exec -i vault-0 --'
    read -rs ADMIN; echo        # type the Vault admin token (hidden)
    # vrun: the token goes first on stdin (read into the pod shell's environment, not argv), then the script text
    vrun() { { printf '%s\n' "$ADMIN"; cat; } | ssh proxmox "$VK sh -c 'read -r VAULT_TOKEN; export VAULT_TOKEN; sh -s'"; }
    vrun <<'EOF'
    vault policy write intuit-token-rotator - <<'HCL'
    path "vibexgen/data/intuit-test" { capabilities = ["read", "patch"] }
    HCL
    vault auth list | grep -q '^approle/' || vault auth enable approle
    vault write auth/approle/role/intuit-token-rotator token_policies=intuit-token-rotator token_ttl=15m token_max_ttl=30m \
      secret_id_ttl=720h secret_id_num_uses=0 bind_secret_id=true
    EOF
    RID=$(vrun <<'EOF'
    vault read -field=role_id auth/approle/role/intuit-token-rotator/role-id
    EOF
    )
    SID=$(vrun <<'EOF'
    vault write -f -field=secret_id auth/approle/role/intuit-token-rotator/secret-id
    EOF
    )
    kc() { printf 'add-generic-password -U -s redevops-intuit-token-rotator -a %s -T "" -w "%s"\n' "$1" "$2" | security -i; }
    kc role_id "$RID"; kc secret_id "$SID"; unset ADMIN RID SID    # Keychain items trust no application: macOS asks on each read, click Allow

    # --- 2. verify (read-only): the identity can read and patch that one path and nothing else ---
    CIP=$(ssh proxmox "kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml -n vault get svc vault -o jsonpath={.spec.clusterIP}")
    ssh -fN -L 18200:$CIP:8200 proxmox; export VAULT_ADDR=http://127.0.0.1:18200
    python -m agentic_os.integration.providers.quickbooks_token_coord check
    #   expect: "capabilities": ["patch", "read"], "has_read_and_patch": true, "can_replace_or_delete": false, other path: ["deny"]

    # --- 3. move the token once: PATCH, fresh read-back by digest, local copy kept; then optionally remove it ---
    python -m agentic_os.integration.providers.quickbooks_token_coord migrate
    python -m agentic_os.integration.providers.quickbooks_token_coord migrate --remove-local    # only after the read-back matched
    export QUICKBOOKS_TOKEN_STORE=vault        # (and keep VAULT_ADDR pointing at the tunnel) so refresh and rotation use Vault

Rotating or revoking the identity: re-run the `SID=` line and `kc secret_id` to issue a new secret id (they expire after 30 days);
`vault delete auth/approle/role/intuit-token-rotator` removes the identity. The realm id stays in the non-secret config file.

`migrate` never overwrites a newer Vault record with an older local file: when Vault already holds the same refresh token, or one rotated from
the local one (its `previous_refresh_token`), nothing is written and the local file only counts as obsolete; a Vault record of an unrelated
lineage is left alone and reported.

**Live check (2026-12-13, sandbox).** One real refresh through the Vault store, then: (1) the refreshed record is in Vault, read back fresh by
digest (version 3 to 5: the lease write and the record write; lease cleared); (2) an authenticated sandbox read with the Vault-managed access
token worked (CompanyInfo, and invoice `SYN-INV-A` 4,200.00); (3) a new process read the record from Vault, made another read and did **not**
refresh again (0 refreshes); (4) the client id and secret digests were unchanged before and after, so the PATCH preserved them. Then the local
token file was removed (`migrate --remove-local`). Observation, one refresh only: Intuit returned the **same refresh token** this time (only
the access token changed), so "rotates on every refresh" holds at most intermittently; the code still treats every response as possibly
rotated. The recovery file `<token file>.pending` is guaranteed for Vault stores too (in `QuickBooksIntegrationProvider.from_env` and
`build_client`): if Intuit accepts a refresh and Vault cannot be written, the new record is kept there and the next call stores it first.

### Unattended renewal of the rotator identity: what exists and what it would take

*What the identity needs today:* a `role_id` (not secret) and a `secret_id` in the Keychain; the `secret_id` was issued with `secret_id_ttl=720h`,
so about 30 days after issue (about 2027-01-12 if issued on 2026-12-13; an estimate: expiry is not readable without an admin token) the login
fails with "role id or secret id wrong, expired or not bound to this role" and someone must issue a new one. Each login reads two Keychain
items and macOS asks for each read, so an attended click is also part of every run on the Mac, by design.

Verified read-only on 2026-12-14, with no admin token and no change anywhere: Vault is reachable and unsealed (1.19.0); the AppRole login
works; **Vault's Kubernetes auth method is enabled** (an unauthenticated bad login reaches role lookup: `invalid role name`), while `jwt`,
`oidc`, `cert`, `userpass`, `ldap` and `github` are not mounted at their default paths; the cluster runs a `vault-agent-injector`; **no pod
currently carries Vault agent annotations**, so there is no existing in-cluster service identity to reuse. The rotator's own policy is
`read` + `patch` on the one path (`check` above), so it cannot mint secret ids. Not readable without an admin token (so unverified): the role's
current `secret_id` expiry, the Kubernetes auth config and its roles. A read-only probe of the rotator's token metadata was started but not
answered at the Keychain prompt, so it is not run.

**Conclusion: secure fully unattended renewal of the Mac's `secret_id` is not available** with what exists: every way to mint one needs an
identity with `update` on the role's `secret-id` path, which is a new credential or a broader permission, and there is no channel that could
deliver it to the Keychain. What is supported is option F for the keep-alive (below), and option A to make the manual step rare.

| Option | Removes the recurring step? | Needs | Verdict |
|---|---|---|---|
| A. Longer `secret_id_ttl` (for example 2160h = 90 days) | Reduces it from monthly to quarterly. | One owner command (below). | Low risk; simplest; still manual. |
| B. Rotator mints its own next `secret_id` | Yes | `update` on `auth/approle/role/intuit-token-rotator/secret-id`: a broader policy. | **Rejected**: it would let a stolen token mint credentials. |
| C. Vault Agent on the Mac (auto-auth AppRole) | No | The same `secret_id` on disk (weaker than the Keychain). | **Rejected**: moves the problem, adds a plaintext secret. |
| D. Response-wrapped `secret_id` | Only if something unattended can mint and deliver it | An issuer identity with `update` on that `secret-id` path (a new credential) and a delivery channel to the Mac. | Not without a new identity; no channel exists. |
| E. CIDR binding (`secret_id_bound_cidrs`, `token_bound_cidrs`) | No | Vault sees the tunnel's exit address, not the Mac's. | Hardening only, and fragile through the ssh tunnel. |
| F. Run the keep-alive refresh inside the cluster with Vault Kubernetes auth (service account, no `secret_id`) | Yes, for the keep-alive. | Kubernetes auth is enabled (verified); a new Kubernetes auth role bound to a new service account and the existing `intuit-token-rotator` policy (admin token typed by the owner), and a CronJob running the refresh. | The only fully unattended design; new infrastructure, so it needs a separate owner decision. |

*When the owner must next act:* with the current `secret_id` about 2027-01-12 (720h after issue, estimate); after option A, 90 days after the reissue.

*Recommendation:* option A now (a one-line, owner-side change); consider F only if the sandbox keep-alive matters beyond demo days. Note the
real limit is Intuit, not Vault: the refresh token has a 100-day life, so if nothing refreshes it for 100 days the owner must reconnect by
browser consent anyway; the demo's own use (or one monthly refresh) keeps it alive.

*Owner-side commands for option A* (run on the Mac, in the terminal; the admin token is typed at a hidden prompt, as in the block above;
do not run this through an agent). The role change affects only secret ids issued afterwards, so issue a new one and replace the Keychain item:

    read -rs ADMIN; echo
    vrun <<'EOF'      # vrun and kc as defined in the block above
    vault write auth/approle/role/intuit-token-rotator secret_id_ttl=2160h
    EOF
    SID=$(vrun <<'EOF'
    vault write -f -field=secret_id auth/approle/role/intuit-token-rotator/secret-id
    EOF
    )
    kc secret_id "$SID"; unset ADMIN SID

Optionally destroy the old secret id by its accessor (`vault list auth/approle/role/intuit-token-rotator/secret-id`, then
`vault write auth/approle/role/intuit-token-rotator/secret-id-accessor/destroy secret_id_accessor=<accessor>`); otherwise it expires on its own.

### Excel working paper and the combined workflow

`python -m agentic_os.integration.experiments.excel_working_paper_check` verifies the three-sheet working paper as a real `.xlsx`:
a save without the approval envelope is refused and creates nothing; the saved file is re-opened and its snapshot (values, formulas,
formats) compared with what was built; every figure is recomputed outside the workbook with exact `Decimal` arithmetic and compared with the
exact formula evaluator; LibreOffice (installed through Homebrew cask `libreoffice`, no other package touched) recalculates a temporary
copy and every formula cell is compared; an edit needs the envelope (refused edit leaves the bytes identical; an approved edit changes
exactly one cell and the tie-out and close status follow it; a second approved edit restores it). The Excel file is a local export, not a
live link.

`python -m agentic_os.integration.experiments.prepayout_workflow` runs the whole workflow up to the payout-dependent step and labels every
step: LIVE (Stripe test account and QuickBooks sandbox, reads only), LIVE-REFUSAL (the engine against the live sandbox must stop and write
nothing; the POSTs to the company are counted), HYBRID (the figures read live, run through the full control path against a synthetic
QuickBooks with a synthetic payout id and bank deposit), FILE (the Excel checks). It never writes a clearing entry or a deposit to the live
sandbox, and 9,263.80 stays the "expected payout (unverified)" until the real payout is verified.

### Run log

Live results are recorded here only after they happen; everything not listed here is fixture-tested only.

2026-12-13, QuickBooks **sandbox** company (CompanyInfo check passed; the company is a sandbox, never production), redirect URI
`http://localhost:8976/callback` registered under the app's Development settings:

* Browser consent completed through the loopback connect step; the refresh token and realm id were stored in the owner-only token file
  before anything used them. Not in Vault (the Mac's Vault identity is read-only).
* Accounts: bank `1150040000`, clearing `1150040001`, fees `1150040002`, dispute hold `1150040003`, adjustment suspense `1150040004` were
  created; refund settlement adopted the company's existing Accounts Receivable account `84`. These are non-secret ids.
* `quickbooks_seed books --apply` created 10 documents (re-running reports them all present): customer `100000001`, item `19`, invoices
  `SYN-INV-A` (id 145, 4,200.00), `SYN-INV-B` (146, 3,550.00), `SYN-INV-C` (147, 2,250.00), payments 148-151 (4,200.00, 3,550.00,
  2,070.00, 180.00; all three invoices end with balance 0), and credit memo `SYN-CN-B` (152, 250.00, `redevops:credit-for=SYN-INV-B;`).
* Read back by a fresh query of the sandbox: the three invoice totals and balances and the credit memo above.
* **No bank deposit was created** (no verified `po_` exists), and **no reconciliation write was run**: the 9,263.80 stays an
  expected payout (unverified). The account-type conventions (A/R adopted for refunds, Other Current Asset for the dispute hold) were
  accepted by Intuit for creation; a clearing-entry write using them is still unrun.
* Stripe has not been called by this run; Stripe and Excel remain not live-verified.

2026-12-13 (later), against the real Stripe TEST account and the QuickBooks sandbox; reads only, nothing written to either:

* Stripe, with the merged `sk_test_` opt-in: `GET /v1/balance` was the first call and reported `livemode: false`. The account's 11 balance
  transactions equal the seeded scenario: four payments (4,200.00 / 3,550.00 / 2,070.00 / 180.00), gross 10,000.00, card fees 291.20,
  dispute fee 15.00, refund 250.00, dispute 180.00, net 9,263.80. No payouts exist yet (0 found), so the net is still the
  "expected payout (unverified)". No key text was printed.
* QuickBooks sandbox: `SYN-INV-A/B/C` (4,200.00 / 3,550.00 / 2,250.00) are paid in full by payments of 4,200.00 / 3,550.00 / 2,070.00 + 180.00,
  and the 250.00 credit memo is held against `SYN-INV-B`. No clearing entry and no deposit exist for the payout.
* The engine run against the live sandbox with a stand-in payout stopped on a variance (payout 9,263.80, bank deposit 0) and sent no write:
  0 POSTs to the company. A run-wide counter shows 0 writes to QuickBooks and 0 non-GET calls to Stripe.
* Excel: 12 of 12 checks passed on the saved three-sheet workbook, including LibreOffice recalculation of 71 of 71 formula cells (LibreOffice
  26.8.3 installed with `brew install --cask libreoffice`).
* Not yet live: the clearing-entry write and the read-back against the sandbox, the bank deposit, and any payout-dependent step (they need the
  automatic payout that matures 2026-12-20). (The Vault token store was exercised live later the same day; see the last entry.)


## Stripe test mode and the reference figures (10,000.00 / 329.30 / 250.00 / 180.00 / 9,240.70)

Arithmetic first: 10,000.00 - 329.30 - 250.00 - 180.00 = 9,240.70. The set is **consistent with Stripe's documented US pricing**:
81 card charges (73 x 120.00, 6 x 110.00, 1 x 180.00, 1 x 400.00 = 10,000.00) at 2.9% + 0.30 give 314.30 in fees, plus the 15.00
dispute-received fee = 329.30; a 250.00 partial refund of the 400.00 charge returns no fee; the disputed 180.00 charge is withdrawn
(a balance transaction of type `adjustment`, reporting category `dispute`, amount -180.00, fee 15.00). `tests/_stripe_qbo_fakes.py`
`deck_shaped_payout()` builds exactly this and the engine reconciles it.

Can **test mode** produce it? Probably, with care, but this has not been tried:

* Charges, partial refunds and disputes can all be created in test mode. Card `4000000000000259` yields a charge that is then
  disputed (a $15 dispute fee is applied); `4000000000000077` credits the available balance immediately. Fees are simulated from the
  account's pricing, so a standard US account shows 2.9% + 0.30.
* The obstacle is the **payout**, not the transactions. `GET /v1/balance_transactions?payout=` itemises **automatic** payouts only;
  a manual payout cannot be itemised that way (the provider refuses one rather than return an empty list). Automatic test payouts
  follow the account's schedule, and everything that settles in the window lands in the same payout, so exactly 9,240.70 needs a
  dedicated, otherwise empty Stripe account or sandbox, and all the activity created inside one payout window.
* Dispute amounts follow the disputed charge (the full amount), which is why the figure set uses a 180.00 charge for the dispute and
  a separate 400.00 charge for the partial refund.

If the exact net cannot be hit (a stray test balance transaction, a payout window split, rounding of a different pricing plan), the
closest **consistent** set that needs no special account is the same structure scaled to whatever the payout contains: the
reconciliation is figure-agnostic, it requires only `gross - fees - refunds - dispute = net` per payout. The reference figures are not
changed by this work; if a walkthrough must show them exactly, the synthetic payout above is the way to produce them offline.

## Live-verification runbook

Nothing below has been run. Credentials are never typed into a chat, a commit or a shell history: set them in the shell session that
runs the check, from a secret store, with `HISTCONTROL=ignorespace` or a prompt.

### 1. Intuit developer portal (operator)

1. developer.intuit.com -> sign in -> Dashboard -> create an app, platform "QuickBooks Online and Payments", scope **Accounting**
   (`com.intuit.quickbooks.accounting`).
2. App -> Keys & credentials -> **Development** tab: copy the Client ID and Client Secret. Add the Redirect URI the connect flow will
   use (for the loopback flow `http://127.0.0.1:<port>/callback`; for the Intuit OAuth 2.0 Playground the URI it displays).
3. Sandbox: the portal creates a sandbox company with the developer account (Dashboard -> Sandbox). Note its **Realm ID** (company id).
4. Create, in that sandbox company, the accounts the entry needs, and note their numeric `Id`s: a bank account, a clearing account, a
   fees (expense) account, a refund-settlement account, a dispute-hold account (an *Other Current Asset*), and a suspense account.
   Six *different* accounts: the role of a ledger line is recovered from its account on read-back.
5. Production (later): production keys require Intuit's app assessment; that process, its timing and its terms are the operator's to
   confirm with Intuit (not verified here). Set `QUICKBOOKS_ENVIRONMENT=production` and use the production realm and keys only after it.

### 2. Stripe dashboard (operator)

1. Use a **test-mode** account (or sandbox) that holds only the activity for the payout under test.
2. Developers -> API keys -> **Create restricted key** with read access only to Payouts and to Balance / balance transactions
   (verify the exact permission names in the dashboard; grant no write permission). The key starts `rk_test_` in test mode.
   The provider refuses a full secret key (`sk_`) unless explicitly told otherwise.
3. Optionally pin the API version: the default is `2026-11-18.endive` (override `STRIPE_API_VERSION`).

### 3. Environment (the shell that runs the check)

    export STRIPE_API_KEY=...            # rk_test_... restricted read-only key
    export QUICKBOOKS_ENVIRONMENT=sandbox
    export QUICKBOOKS_REALM_ID=...       # numeric company id
    export QUICKBOOKS_CLIENT_ID=...
    export QUICKBOOKS_CLIENT_SECRET=...
    export QUICKBOOKS_REFRESH_TOKEN=...  # first run only (bootstrap); afterwards the rotated one lives in the token store
    export QUICKBOOKS_TOKEN_STORE_PATH=$HOME/.config/redevops/quickbooks-sandbox.json   # optional; created 0600, parent 0700
    export QUICKBOOKS_ACCOUNT_BANK=...  QUICKBOOKS_ACCOUNT_CLEARING=...  QUICKBOOKS_ACCOUNT_FEES=...
    export QUICKBOOKS_ACCOUNT_REFUNDS=...  QUICKBOOKS_ACCOUNT_DISPUTE_HOLD=...  QUICKBOOKS_ACCOUNT_ADJUSTMENT=...

The first refresh token comes from the Intuit OAuth 2.0 Playground (pick the app, scope Accounting, authorise the sandbox company; it
shows a refresh token and the realm id), or from the connectors loopback flow once released. **Intuit rotates the refresh token on
every refresh**: the old one dies. The provider persists the new one *before* using the new access token and never prints either; if
the store cannot be written it fails loudly instead of continuing. Refresh tokens expire after 100 days.

### 4. Offline checks first (no network)

    PYTHONPATH=$PWD:$PWD/apps python -m pytest -p no:cacheprovider tests/test_integration_quickbooks.py \
      tests/test_integration_stripe_payouts.py tests/test_payout_reconciliation_parity.py tests/test_integration_business.py -q

### 5. Read-only live checks

Run each in a Python session with the environment above; each is a GET and writes nothing.

    from agentic_os.integration.providers import StripePayoutsProvider, QuickBooksIntegrationProvider
    s = StripePayoutsProvider(); print(s.health())
    q = QuickBooksIntegrationProvider.from_env(); print(q.health())            # token refresh + one Account query
    print(s.read_object("payout", "po_...").normalized_fields)                 # an AUTOMATIC payout id from the dashboard
    print(len(s.search_objects("balance_transaction", {"payout": "po_..."})))

Confirm: the totals match the dashboard's payout detail; a manual payout is refused (not returned as empty); `has_more` pagination
is followed for a payout with more than 100 transactions.

### 6. The write, in the sandbox company only

1. Seed the invoices the payout's refund and dispute refer to (Customer + Invoice with DocNumbers), create the bank deposit with
   PrivateNote `redevops:payout=<po_...>;` and, for the refund, a credit memo with `redevops:credit-for=<DocNumber>;`.
2. Build the provider with the invoice link and an approval that accepts exactly the fingerprint you reviewed:

        invoice_refs = {"ch_...": "<DocNumber>", "re_...": "<DocNumber>", "du_...": "<DocNumber>"}
        stripe = StripePayoutsProvider(invoice_refs=invoice_refs)
        qbo = QuickBooksIntegrationProvider.from_env(approval=lambda action, fp: fp == "<fingerprint you reviewed>")

   Run the engine once with the default (denying) approval: the exception it raises names the fingerprint; review the lines, then
   approve that fingerprint only.
3. Run `run_payout_reconciliation(stripe, bank, qbo, "po_...")`. Then, in QuickBooks itself, open the entry: lines balanced, the
   dispute line is a debit to the dispute-hold *asset* account, no expense or write-off line other than fees.
4. Run it again: no second entry (`created: false`). Confirm what the provider cannot know offline: **is the DocNumber honoured**, does
   a replayed `requestid` return the original entry, are the three conventions above readable, does a restricted Stripe key suffice.
5. Only after these pass may a capability row be moved from `VERIFIED/contract` to a live status, with the date, the API versions
   and the account used recorded beside it.

## Data handling

* Provider responses are **untrusted data**: whitelisted fields only, text length-capped and stripped of control characters, ids
  matched against strict patterns before they reach a URL or a query (query values are escaped and field names validated).
* **No provider data is persisted by these providers.** The only thing written to disk is the QuickBooks token record (0600 file
  in a 0700 directory, atomic replace). Tests assert this (`test_provider_data_is_never_written_to_disk*`). A response is held in
  memory for the call and in a per-instance cache of already-read ids; nothing is written to a log, a knowledge base, an episode
  store or a dataset that could feed learning.
* Test fixtures are synthetic (each carries a `_note` saying so). Do not paste real responses into fixtures.
* Terms: Intuit's newer terms are reported to bar using Intuit data to train or fine-tune AI models (unconfirmed), and Stripe Output
  Data may not be used to train look-alike ML models. The provider-policy registry on branch `feat/provider-policy`
  (`provider_data_use.yaml`) already carries provider-level entries for both, all `UNREVIEWED`, where training is prohibited or
  unknown (denied). The capabilities added here inherit the provider entry; a capability block may only tighten it, so nothing
  further was declared. Counsel must read the live terms before any of those entries moves off `UNREVIEWED`.

2026-12-13 (evening), QuickBooks **sandbox**, token store moved to Vault:

* AppRole `intuit-token-rotator` (policy: `read` + `patch` on `vibexgen/data/intuit-test` only) was created by the owner; `check` passed and
  the token record was PATCHed in (digest read-back matched, version 3).
* One real refresh through the Vault store (lease, CAS, adopt-newer): accepted by Intuit; the new access token was persisted to Vault (version
  5) and read back by digest; Intuit returned the same refresh token this time. Authenticated sandbox reads (CompanyInfo, invoice
  `SYN-INV-A`) worked with the Vault-managed token, also from a second process that did not refresh. `INTUIT_CLIENT_ID` and
  `INTUIT_CLIENT_SECRET` digests were unchanged. The local token file was then removed; Vault is the configured default on this Mac (selection by the config file alone is
  unit-tested; a live run with no environment variables set was attempted but not completed, because the Keychain prompt went unanswered).
* Still not live: any clearing-entry write, the bank deposit, and every payout-dependent step.
