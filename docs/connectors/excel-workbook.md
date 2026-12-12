# Local Excel workbook connector

**Status:** fixture-tested only (synthetic data, temporary directories). Nothing has been run against a real accountant's
workbook, a real Excel installation, or LibreOffice in this repository's test run.

## What it is, and what it is not

It is **file import/export**: it reads and writes `.xlsx` files that sit under one allow-listed directory on this machine.

- It is **not live sync of an open Excel session.** It cannot see what a person has open in Excel, and edits made in Excel
  after a read are not noticed until the next read. If the file is open in Excel while the connector writes, the person's
  copy is stale and Excel will ask which version to keep.
- It is **not the Microsoft Graph path.** Editing a workbook stored in OneDrive/SharePoint is
  `agentic_os/integrations/microsoft_app.py`.
- The workbook is the **accountant's working paper**. It is never an authoritative source for processor events; the
  processor's balance transactions and the accounting system's ledger are.

Code: `agentic_os/integration/providers/excel_workbook.py` (connector + `excel` adapter),
`excel_payout_workbook.py` (the three-sheet builder), `excel_formula_eval.py` (exact formula evaluator).
Tests: `tests/test_excel_workbook_connector.py`.

## Install

openpyxl (MIT licence; its one dependency, et-xmlfile, is MIT) is an optional extra: `pip install -e ".[excel]"` from a
checkout. Without it the connector reports itself unavailable; nothing else changes. The `dev` extra does not include it, so on
a runner without openpyxl the connector tests are skipped by name.

## Guarantees

| Property | How |
|---|---|
| Only allow-listed files | `realpath` must stay inside the root; `..`, outside absolute paths, escaping symlinks, any symlinked workbook on write, non-`.xlsx` (`.xlsm` refused), oversize files and zip bombs are refused. |
| Governed writes | Writes need a `GovernedEnvelope` (as in `microsoft_app`); with none the write is refused and the file is untouched. Reads need none. |
| Formula preservation | Writes load the workbook with formulas, never `data_only`. A single-cell edit leaves other formulas, number formats, column widths, merged cells, freeze panes, defined names and other sheets as they were (tested). Text that begins with `=` is stored as text; only `kind="formula"` writes a formula. |
| Atomic + backup | New file written beside the original, verified, original copied to `<name>.xlsx.bak-<utc>-<hash>`, then `os.replace`. A failure leaves the original byte-identical. |
| Independent verified write-back | The saved file is re-opened fresh and compared cell by cell (formula strings, values, number formats) plus widths, merges, names and package parts against what the edit should have produced, computed from the **before** snapshot. `WriteReport` carries the result; `verify(path, snapshot)` re-checks later and detects out-of-band changes. |

## Existing workbooks and structured tables

Writes open the existing file, change only what was asked, and keep everything else: other sheets, styles, defined names,
data validations and conditional formats (all part of the verified snapshot; the lossy-part refusal below still applies).

Tables (Excel ListObjects): `list_tables`, `read_table` (data rows and totals row, formulas as `=` strings),
`write_table_rows` and `rename_table_column`.

- `write_table_rows(..., start=None)` appends after the last data row and **extends the table `ref` and its autoFilter
  `ref`**; a totals row is moved down with its formulas. `start=i` overwrites from data row `i` in place. New rows copy
  the style of the row above and take the column's calculated-column formula when the caller gives no value. The table
  name, style info, column names, header cells and defined names are kept.
- Refused, with the file untouched: unknown columns; an extension that would overlap another table, a merged range or any
  non-empty cell; editing a header cell through `write_cells`; renaming a header that any structured reference
  (`Table[Col]`, `[#This Row]`, `[@Col]`) in a cell formula, defined name, validation, conditional format or calculated
  column uses (renaming an unreferenced header is allowed and updates both the cell and the table column).
- Defined names that point at a table's old cell range (not at `Table[...]`) are not re-pointed.

## Calculation is separate from preservation

openpyxl has no calculation engine. A write report therefore keeps three facts apart for each formula cell:
**formula preserved** (the formula text survived the re-open), **cached value absent** (or present, if a spreadsheet
application wrote one; we never call that verified), and **calculated value verified by `<mechanism>`**.

`verify_calculation(path)` (also `workbook.verify_calculation`, and `calc_check=True` on a write) runs the only
calculation check there is:

- Mechanism: headless LibreOffice (`soffice --headless --convert-to xlsx` into a temporary directory, read back with
  `data_only=True`) compared cell by cell with an exact `Decimal` computation done **outside** the workbook: the caller's
  `expected` values (for example the manifest) or `excel_formula_eval`. The file itself is never replaced.
- Status per cell: `verified`, `mismatch`, `not_checked` (the evaluator cannot compute it and no expected value was given),
  or `not_verified`. Overall: `verified`, `partially_verified`, `mismatch`, or `not_verified`.
- **No `soffice` means `not_verified` with the reason, for every cell. It never passes by default.** LibreOffice was not
  installed where this was built, so the comparison logic is tested with a stand-in runner that injects cached values
  (it is not LibreOffice); the test against the real engine is skipped by name where `soffice` is absent.
- Not covered: Excel-only functions, volatile functions (`NOW`, `RAND`, ...), external links, and table structured
  references (the evaluator refuses them; LibreOffice resolves them only in part), so formulas such as `SUM(Table1[Col])`
  are reported `not_checked` unless the caller supplies the expected value.
- The `formulas` library (pure-Python cross-check) is **not** a dependency of this repository and is not used.

Each capability of the `excel` provider is declared once, in `CAPABILITY_DECLARATIONS` (name, write, tier), so provider-policy
fields can be added in that one place.

## Limits

- **openpyxl does not compute formulas.** A formula written or re-saved by openpyxl has **no cached value** until Excel or
  LibreOffice opens and saves the file. Anything that trusts cached values (previews, some importers) shows empty cells.
  `read(values=True)` and `WriteReport.formula_cells_without_cached_value` make this visible.
- `recalculate(path)` computes values with headless LibreOffice (`soffice --headless --convert-to xlsx`) on a **temporary
  copy** for verification; it never replaces your file. Where `soffice` is not installed it returns `available=False` with the
  reason. LibreOffice was **not** installed where this was built, so that path is fixture-tested with a fake runner only; the
  real-LibreOffice test is skipped by name where it is absent.
- `excel_formula_eval` evaluates exactly the formulas the builder uses (`+ - * /`, comparisons, `SUM SUMIF SUMIFS COUNTIF
  ROUND ABS IF AND OR`) in `Decimal` and refuses anything else. It checks that the sheet's arithmetic is what it claims; it
  is not a spreadsheet engine and does not replace opening the file in Excel.
- openpyxl drops or alters what it does not model: pivot tables and caches, slicers, macros, form/ActiveX controls,
  external-link caches, embedded objects, threaded comments, and it may lose charts, shapes and images. If such parts are
  present the write is **refused** unless `allow_lossy=True`. Conditional-formatting and data-validation extensions are not
  detected individually. Encrypted workbooks cannot be read.
- Workbook content is untrusted input: sizes are bounded and no external reference is followed.

## The payout workbook

`build_payout_workbook(sample_scenario())` (optionally with a `PayoutReconOutcome`) produces `Invoice Register`,
`Payout Reconciliation` and `Exceptions & Close`. Inputs are exact decimals from integer minor units, highlighted in the
sheet, and carry source identifiers (invoice numbers, receipt ids, processor balance-transaction ids, payout id, accounting
entry id). Everything derived is a formula with `ROUND(...,2)`. For the synthetic reference sample it ties out as invoices
10,000.00, fees 329.30, refund 250.00, dispute hold 180.00, net payout and bank deposit 9,240.70, difference 759.30. The
refund and the dispute hold are listed as open items for review, with sign-off cells left blank. The clearing-entry policy it
shows is a proposal that **needs review by a competent accountant**.
