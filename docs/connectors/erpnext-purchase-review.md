# Read-only purchase review · E1 subset

`agentic_os.integrations.purchase_review.review_purchase` is a library function. No public tool, handler, deployment, approval or write was added. Invoke it only behind existing authorization, with trusted tenant-scoped ERPNext and Google Workspace or Microsoft Graph clients, a company, an authorized invoice ID and a fixed approved spreadsheet ID. Do not accept endpoints or sheet identifiers from external prompts. ERPNext remains authoritative. The account must enforce company scoping independently. Use HTTPS outside the local disposable loopback test.

## Input and output

The review reads one submitted Purchase Invoice and its linked Purchase Order and Purchase Receipt by exact ID. It checks child keys, supplier, company, ordering of dates, unit and amounts. It reads a dedicated, reviewed Google Sheets or Excel schedule through the existing DocCapability.SHEET_READ adapter. The complete schedule must fit in Rates!A1:I100 with fewer than 100 contiguous rows, no header, no other schedule rows elsewhere and nine text cells per row.

|Company|Supplier|Item code|Unit|Currency|Start inclusive|End inclusive|Revision|Price in major units|
|---|---|---|---|---|---|---|---|---|
|Fixture Tools|Fixture Parts|PART-42|Nos|USD|2026-01-01|2026-12-31|amendment|11.25|

Google explicitly requests unformatted values so a rounded display string cannot conceal numeric cells. Text produced by a Google formula remains indistinguishable from literal text in this mode. Restrict the trusted source to reviewed schedules. For Graph, pass the explicit drive ID as drive_id and the workbook item ID as sheet_id. The existing adapter creates a non-persistent workbook session when available. Require the exact Rates!A1:I100 address, 100 rows of nine cells, matching values and formulas matrices of literal text, and empty trailing rows. Numeric cells are rejected before JSON conversion in both paths. Neither path verifies a live tenant or grants permission to read one.

Only one revision may cover the invoice posting date. Each source is read twice to detect changes. This is a consistency check, without a distributed snapshot guarantee. The caller must establish that the schedule is complete, current and approved. End users cannot grant authority by editing it.

PurchaseReview extends BusinessObject and includes Provenance with document, line and modification references plus the sheet observation digest. Treat those identifiers as scoped data. The signed price variance is billed quantity multiplied by the difference between invoice and agreement rates in USD cents. Quantity exceeding this receipt is a separate exception. Never interpret that price variance as total recoverable loss. The result describes one invoice line only. It cannot detect cumulative overbilling, separate credits, all downstream returns or prior payments. It does not authorize payment.

Missing, conflicting or unsupported evidence yields unknown with no calculated amount. Restrict the comparison to single-line USD documents with whole positive quantities, one-to-one units and no taxes or discounts. Reject fractional cents. Multiple lines, other currencies, custom field mappings, sync, event processing, continuous freshness, second-company tenant qualification and live SaaS remain outside this slice. No licensing or distribution changes.

## Disposable qualification · 2026-12-21

Base c284ec27. On Proxmox, cached frappe/erpnext:v16.36.1 image ID
`sha256:e0e0f583ba114cf0a8dcdf5967d2580eed9fda2a1f6fbcb36b8e827f00a050c0`
reported ERPNext 16.36.1 and Frappe 16.35.0. Used a fresh site, MariaDB 11.8 and Redis 7 Alpine sharing a network namespace without external interfaces. No published ports. The fresh setup identity submitted a synthetic order of 10, receipt of 8 and invoice of 6 at USD 12 each, with exact links. The ERP rejected an attempted USD 13 invoice against the USD 12 order during fixture construction. Its validation stayed enabled.

The separate test principal had company restriction Fixture Tools and read permission with no write permission on all three document types. For a disposable site only, mount a private JSON array of its generated API key, secret and invoice ID at /run/synthetic.json, set NRERP_DISPOSABLE=1 and use the site on loopback port 8000. No credential material belongs in the repository. GoogleWorkspaceDocsAdapter and MicrosoftWorkbookDocsAdapter used their existing HTTP clients with injected synthetic transports. No cloud traffic or SaaS identity was qualified.

The pinned Python 3.12 runner exercised tests/test_purchase_review.py, tests/test_erpnext_quote_source.py tests/test_erpnext_receivables_source.py, tests/test_integrations_google_app.py and tests/test_integrations_microsoft_app.py. 135 passed and two unrelated optional live quote and sales receivables tests skipped because those credentials were unset. The isolated ERPNext case also passed alone. Expected and observed variance was 450 cents on the six invoiced units. A wrong company request returned unknown.

Independent Frappe reads ordered by name covered the three headers and their three child tables, four GL entries and one stock ledger entry. For each table the check hashed all fields serialized as sorted-key JSON with non-JSON types rendered as strings. SHA-256 of the eight table names, counts and hashes was identical before and after the runs, `30a95478500db92ddc9057c99cd4b8d5043dcf24208ddd2dac28460de34f7df9`. This comparison covers the named operational records only. Generated IDs and timestamps vary between sites.

## Offline contract schedule

A caller with an already authorized CSV read can also supply the existing file adapter's successful `sheet.read` result. The review never opens the source path. For this mode `sheet_id` is the expected lowercase SHA-256 of the approved text rows in order, encoded with `json.dumps(rows, separators=(",", ":")).encode("utf-8")` using default ASCII escaping. Obtain this digest independently from the reviewed contract version. Computing it from untrusted incoming data would defeat the comparison. Recheck approval, freshness and tenant access before using a snapshot. Scope and dated terms use the same rules as the cloud schedules.

```python
review = review_purchase(
    erp, authorized_csv_result, company=company, invoice=invoice_id,
    sheet_id=approved_schedule_digest,
)
```

The evidence reference contains a row digest and no local path. Snapshot mode checks the supplied rows twice, without checking whether another file has since replaced the original. An altered price with the old digest returns unknown. On the isolated ERPNext site the native CSV reader and actual ERP HTTP client together found the 450-cent difference with no transport mocks. The same eight-table comparison stayed unchanged.
