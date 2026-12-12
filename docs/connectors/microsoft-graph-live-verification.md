# Microsoft Graph workbook adapter: live-verification runbook

**Status (2026-12-12): NOTHING HAS BEEN VERIFIED AGAINST A REAL MICROSOFT 365 TENANT.** The adapter
(`agentic_os/integrations/microsoft_app.py`, `MicrosoftWorkbookDocsAdapter`) is complete as code and is tested only
against a fake Graph server that checks request shapes (`tests/test_integrations_microsoft_app.py`) and against the
live adapter factory (`tests/test_integrations_live.py`). Every Graph behaviour below that is marked *confirm* is an
assumption taken from the Graph documentation as the author understood it, not an observation. Passing the fixture
tests is not evidence that Microsoft behaves this way. This is **file-level API access** to a workbook stored in
OneDrive or SharePoint, not live co-editing of an Excel window a person has open.

## What the adapter calls

| Capability | Graph requests (v1.0) |
|---|---|
| `sheet.read` | `POST .../items/{id}/workbook/createSession` (`persistChanges: false`), `GET .../worksheets/{sheet}/range(address='A1:B2')` with the `workbook-session-id` header, `POST .../workbook/closeSession` |
| `sheet.write` | `createSession` (`persistChanges: true`), `GET` range (preflight for existing formulas), `PATCH` range with `formulas` (any `=` cell) or `values`, plus `numberFormat` when supplied, `closeSession`; then a fresh non-persistent session and `GET` range to verify |
| `document.create` | `PUT /me/drive/root:/{path}:/content?@microsoft.graph.conflictBehavior=fail` (or `replace` when the request says `replace: true`) |
| `observe` | the same range read, or `GET .../items/{id}` |

Paths use `/me/drive/items/{id}` or, when the request carries `drive_id`, `/drives/{drive_id}/items/{id}`.

## Permissions (confirm against Microsoft Learn before registering)

Least privilege for the calls above, as understood by the author:

| Mode | Scope | Notes |
|---|---|---|
| Delegated (a person signs in) | `Files.ReadWrite` | covers workbook range read/write and file upload in that person's OneDrive and files they can reach. `User.Read` and `offline_access` are also requested by the hosted Connect (`hosted_oauth.py`) for identity and refresh tokens. A read-only deployment can use `Files.Read`, but then `sheet.write` and `document.create` will fail with 403. |
| Application (no signed-in user) | *confirm*: `Files.ReadWrite.All` is broad (every file in the tenant). Narrower options to check in the docs: `Sites.Selected` or `Files.SelectedOperations.Selected`, granted per site or per file through a separate permission-grant call. | The adapter's default path `/me/drive` does not exist for an app-only token; use `drive_id` in the request. App-only operation has **not** been designed or tested here. |

Do not request `Files.ReadWrite.All`, `Sites.ReadWrite.All` or mail scopes for this adapter.

*Confirm:* whether the Excel (workbook) API is supported for the account type you test with. As the author understands
it, it is supported for OneDrive for Business and SharePoint document libraries (work or school accounts) and has
restrictions on personal OneDrive. Use a work or school test tenant.

## What the operator must do

1. **Test tenant and throwaway workbook.** Use a non-production tenant or a test user. In that user's OneDrive for
   Business create `ReDevOps-Graph-Test.xlsx` with a sheet named `Sheet1` (cells empty) and a sheet named
   `Payout Reconciliation`. Put a formula in `Sheet1!C1` (for example `=A1+B1`) so the formula-preservation step
   has something to protect. Never use a real accounting workbook.
2. **Register an app in Microsoft Entra ID** (Entra admin center, App registrations, New registration):
   - Supported account types: *single tenant* for the test.
   - Redirect URI (Web): `https://<your-host>/api/apps/connect/callback` for the hosted Connect flow (the value
     `hosted_oauth.py` builds), or the loopback URI your chosen token tool requires.
   - API permissions: Microsoft Graph, **Delegated**: `Files.ReadWrite`, `User.Read`, `offline_access`. Grant admin
     consent if your tenant requires it for these scopes (a tenant administrator action).
   - Certificates & secrets: create a client secret only if you use the hosted Connect flow.
3. **Supply the token without putting it in a chat or a file in the repository.** Two supported routes:
   - *Hosted Connect (preferred, refreshes itself):* set `MICROSOFT_CLIENT_ID` and `MICROSOFT_CLIENT_SECRET` in the
     deployment environment (see [SECRETS.md](../SECRETS.md) for where this platform keeps secrets: the secrets file
     `~/.config/redevops/secrets.env` with mode 0600, the keyring or Vault) and complete the sign-in in a browser.
   - *One-off test token:* obtain a delegated access token yourself with a tool you trust (for example a device-code
     sign-in), write it to a file readable only by you, and load it into the shell that runs the script below, for
     example `read -rs MICROSOFT_ACCESS_TOKEN; export MICROSOFT_ACCESS_TOKEN` and paste it at the hidden prompt.
     Access tokens expire after roughly an hour (*confirm* for your tenant policy). Never paste a token into an agent
     conversation, a commit, an issue or a log. The adapter reads it from `EnvSecretResolver` at the moment of use and
     never stores it.
4. **Find the item id** of the workbook (Graph Explorer, or `GET /me/drive/root:/ReDevOps-Graph-Test.xlsx`; the `id`
   looks like `01ABCDEF...!123`) and export it as `GRAPH_TEST_ITEM_ID`.

## Test script

Run from a checkout, in an environment where the agentic-os package is importable. It prints results and verification
reports, never the token. It performs real writes on the throwaway workbook.

```python
import json, os
from agentic_os.integrations import EnvSecretResolver
from agentic_os.integrations.execution import GovernedEnvelope
from agentic_os.integrations.microsoft_app import microsoft_docs_adapter

ad = microsoft_docs_adapter(EnvSecretResolver(), credential_ref="microsoft:token")
item = os.environ["GRAPH_TEST_ITEM_ID"]
env = lambda cap: GovernedEnvelope(intent_hash="live-verification", capability=cap, provider="microsoft", tier=2)

def show(step, res):
    print(step, "ok" if res.ok else "FAIL", res.error)
    print(json.dumps(res.data, indent=2, default=str)[:1500])

print("connect", ad.connect({}, "microsoft:token").connected, "health", ad.health().healthy)
show("S1 read", ad.execute("sheet.read", {"item_id": item, "worksheet": "Sheet1", "range": "A1:C2"}, None))
show("S2 write values", ad.execute("sheet.write", {"item_id": item, "worksheet": "Sheet1", "range": "A1:B1",
     "values": [[1, 2]], "number_format": "0.00"}, env("sheet.write")))
show("S3 write formulas", ad.execute("sheet.write", {"item_id": item, "worksheet": "Payout Reconciliation",
     "range": "A1:C1", "values": [["Net", 9240.70, "=B1-0"]],
     "number_format": [["@", "#,##0.00", "#,##0.00"]]}, env("sheet.write")))
show("S4 formula guard", ad.execute("sheet.write", {"item_id": item, "worksheet": "Sheet1", "range": "C1",
     "values": [[99]]}, env("sheet.write")))
show("S5 text coercion", ad.execute("sheet.write", {"item_id": item, "worksheet": "Sheet1", "range": "D1",
     "values": [["00123"]]}, env("sheet.write")))
show("S6 create", ad.execute("document.create", {"name": "ReDevOps-Graph-Upload-Test.txt", "content": "hello"},
     env("document.create")))
show("S7 create again", ad.execute("document.create", {"name": "ReDevOps-Graph-Upload-Test.txt",
     "content": "hello"}, env("document.create")))
```

## Expected results and what each step proves

| Step | Expected | If it differs |
|---|---|---|
| connect | `True True` (a token resolved; no network probe is made) | a missing `MICROSOFT_ACCESS_TOKEN` fails closed with "no access token" |
| S1 read | `ok`; `values`, `formulas` and `number_format` are 2x3 matrices; `C1` shows its formula in `formulas` and its result in `values` | 401: token expired; 403: scope missing; 404: wrong item id or an account type without the workbook API |
| S2 write values | `ok`; `verification.verified: true`, `cells_checked: 2`; `session.closed: true`; the cell format reads back `0.00` | `verified: false` lists each differing cell and field. Record it: it is the finding. |
| S3 write formulas | `ok`; `formula_cells: 1`; `C1` on that sheet holds `=B1-0` and displays `9,240.70` after recalculation | *confirm* that the `formulas` property accepted the constants in the same matrix, and that `9240.7` read back equals the number written |
| S4 formula guard | `ok: false`, error names `C1` and `overwrite_formulas`; `C1` unchanged in the workbook | if `C1` changed, stop and report: the preflight did not protect it |
| S5 text coercion | most likely `ok: false` with a `value` mismatch on `D1` if Excel converted `00123` to a number; this is the intended detection | if it reads back as text, record that (the rule is then not needed for plain text) |
| S6 create | `ok`, an item id | 403 means the scope lacks write |
| S7 create again | `ok: false`, `error_code: conflict` (the default never overwrites) | *confirm* that `conflictBehavior=fail` is honoured by the simple-upload `PUT` |

Not exercised by this script and still to be observed: a real `429`/`503` with `Retry-After` (cannot be forced; read
`client-request-id` values from your own request log if you see one), session expiry during a long write, and a
workbook that is open in another editor at the time of the write.

## Evidence to record

For each step: the date, the tenant type (work/school or personal), the scope set the token carried, the printed
`ok`/`error`/`verification` output, and the request ids Graph returned. Redact the tenant name, user principal name and
item ids. Save the redacted record as an evidence card under `docs/evidence/` with status **Internally reproduced** only
after S1 to S7 have run as described; until then the adapter remains *fixture-tested, not live-verified* and no claim
about it should say otherwise (CONTRIBUTING.md, documentation claims).

## Known limits

- Whole-row/column and named ranges are not accepted; use an explicit A1 range of at most 5,000 cells per write.
- Numbers are exact decimals on the wire and in verification, but Excel itself stores IEEE doubles: values beyond about 15
  significant digits will not read back equal and will be reported as mismatches.
- A formula is verified by its text (case- and whitespace-insensitive), not by its computed result.
- Formulas using `WEBSERVICE`, `FILTERXML`, `RTD`, `CALL`, `REGISTER`, `HYPERLINK` or DDE (`|`) are refused.
- Text starting with `+`, `-` or `@` is refused because Excel may interpret it as a formula; pass numbers as numbers.
- This is not a live sync of an open Excel session and does not detect concurrent edits by other people.
