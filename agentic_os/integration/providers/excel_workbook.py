"""Local Excel (.xlsx) workbook connector: import/export of a FILE on this machine.

WHAT THIS IS, PLAINLY: file import/export. It reads and writes ``.xlsx`` files that sit under one allow-listed
directory. It is NOT a live sync of an open Excel session (it cannot see or change what a person has open in
Excel; edits made in Excel after a read are not noticed until the next read), and it is NOT the Microsoft Graph
path (that is :mod:`agentic_os.integrations.microsoft_app`, which edits a workbook in OneDrive/SharePoint via
the Graph API). The workbook is the accountant's working paper; it is never an authoritative source for
processor (Stripe) events.

Library: openpyxl (MIT; optional extra ``agentic-os[excel]``). Without it every operation raises
:class:`ExcelUnavailable` with the install hint; the base install is unaffected.

Guarantees (each tested; see tests/test_excel_workbook_connector.py):

* Allow-list: every path is resolved with ``realpath`` and must stay inside the configured root. ``..``
  traversal, absolute paths outside the root, symlinks that lead out (or any symlinked workbook on write),
  non-``.xlsx`` names (``.xlsm`` is refused), oversize files and zip bombs are refused.
* Writes need a :class:`~agentic_os.integrations.execution.GovernedEnvelope` (same pattern as
  ``microsoft_app``); with none the write is refused and nothing is touched. Reads need none.
* Formula preservation: workbooks are always loaded WITH formulas (never ``data_only``) for a write. A cell edit
  does not disturb other formulas, number formats, column widths, merged cells, freeze panes, defined names or
  other sheets; the write is verified against a snapshot (below). Text that merely starts with ``=`` is stored as
  text (an explicit ``kind="formula"`` is the only way to write a formula).
* Atomic + backed up: the new file is written next to the original under a temp name, verified, the original is
  copied to ``<name>.xlsx.bak-<utc>``, then ``os.replace``. Any failure leaves the original byte-identical.
* Independent verified write-back: the saved file is re-opened FRESH from disk and compared cell by cell
  (formula strings, values, number formats), plus column widths, merged ranges, defined names and the set of
  package parts, against what the edit was supposed to produce, computed from the BEFORE snapshot, not from
  openpyxl's in-memory state. The :class:`WriteReport` records the result.

LIMITS you must know:

* openpyxl does NOT compute formulas. A formula cell written or re-saved by openpyxl has NO cached value until
  Excel or LibreOffice opens and saves the file. Any other reader that trusts cached values (previews, some
  importers, ``data_only`` loads) sees empty cells. ``read(values=True)`` reports which formula cells lack a
  cached value. ``recalculate`` can compute them with headless LibreOffice for VERIFICATION (it never replaces
  your file); where ``soffice`` is not installed it says so and returns ``available=False``. A separate exact
  evaluator for the formulas the payout workbook uses lives in ``excel_formula_eval``.
* openpyxl drops or alters what it does not model: pivot tables and caches, slicers, macros (``vbaProject``),
  ActiveX / form controls, external-link caches, embedded objects, threaded comments, and it may lose some
  charts, shapes and images. If such parts are present the write is REFUSED unless ``allow_lossy=True``; the
  report then lists the parts that disappeared. Conditional-formatting / data-validation extensions are not
  detected individually.
* A password-protected or encrypted workbook cannot be read (refused).
* Workbook content is untrusted input: sizes are bounded and no external references are followed.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..._platform.child_env import child_environment, configured_passthrough
from ...integrations.execution import GovernedEnvelope
from ...integrations.microsoft_app import AppCapability, DocConnection, DocHealth, DocObservation, DocResult
from ...integrations.productivity import DocCapability
from .excel_formula_eval import CellNotEvaluated, Literal, evaluate_workbook

DEFAULT_MAX_BYTES = 25 * 1024 * 1024
MAX_UNCOMPRESSED = 256 * 1024 * 1024
MAX_PARTS = 5000
#: package parts openpyxl cannot be trusted to round-trip (prefix match on the zip member name)
LOSSY_PREFIXES = ("xl/pivotTables/", "xl/pivotCache/", "xl/slicers/", "xl/slicerCaches/", "xl/vbaProject",
                  "xl/activeX/", "xl/ctrlProps/", "xl/externalLinks/", "xl/embeddings/", "xl/threadedComments/",
                  "xl/persons/", "xl/charts/", "xl/drawings/", "xl/media/", "xl/diagrams/")


#: parts openpyxl regenerates or discards without losing workbook content
_BENIGN_DROPS = ("docProps/", "xl/calcChain.xml", "xl/printerSettings/", "customXml/")


class ExcelError(Exception):
    pass


class ExcelUnavailable(ExcelError):
    pass


class ExcelPathRefused(ExcelError):
    pass


class ExcelWriteRefused(ExcelError):
    pass


class ExcelLossyWorkbook(ExcelError):
    pass


class ExcelVerificationFailed(ExcelError):
    def __init__(self, message: str, mismatches: Sequence[str] = ()):
        super().__init__(message)
        self.mismatches = list(mismatches)


def _openpyxl():
    try:
        import openpyxl  # noqa: PLC0415 - optional dependency
    except ImportError as e:  # pragma: no cover - exercised by the optional-dependency contract
        raise ExcelUnavailable("openpyxl is not installed: install the 'excel' extra of agentic-os (agentic-os[excel])") from e
    return openpyxl


# ── edits ───────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class CellEdit:
    """One cell change. ``kind``: ``text`` (always stored as text, even if it starts with '='), ``number``
    (int / Decimal / numeric str; stored exactly) or ``formula`` (must start with '='). ``number_format`` is
    optional; when omitted the cell keeps its existing format."""
    sheet: str
    cell: str
    kind: str
    value: Any
    number_format: Optional[str] = None


class Formula(str):
    """A table-row value that is a formula (must start with '='). Plain ``str`` row values are always text."""


#: The ONE place each capability of the ``excel`` provider is declared (name -> write?, tier). Provider-policy
#: fields (when that schema exists) are added here and nowhere else; the adapter derives everything from it.
CAPABILITY_DECLARATIONS: Dict[str, Dict[str, Any]] = {
    DocCapability.SHEET_READ.value: {"write": False, "tier": 1},
    DocCapability.SHEET_WRITE.value: {"write": True, "tier": 2},
    "table.list": {"write": False, "tier": 1},
    "table.read": {"write": False, "tier": 1},
    "table.write": {"write": True, "tier": 2},
    "workbook.verify_calculation": {"write": False, "tier": 1},
}


def _canon_number(v: Any) -> str:
    d = Decimal(str(v))
    return format(d.normalize(), "f") if d != 0 else "0"


def _cell_repr(cell) -> Optional[dict]:
    v = cell.value
    nf = cell.number_format
    if v is None and nf == "General":
        return None
    if v is None:
        return {"t": "blank", "v": "", "nf": nf}
    if cell.data_type == "f":
        return {"t": "f", "v": str(v), "nf": nf}
    if isinstance(v, bool):
        return {"t": "b", "v": str(v), "nf": nf}
    if isinstance(v, (int, float, Decimal)):
        return {"t": "n", "v": _canon_number(v), "nf": nf}
    if hasattr(v, "isoformat"):
        return {"t": "d", "v": v.isoformat(), "nf": nf}
    return {"t": "s", "v": str(v), "nf": nf}


def _edit_repr(edit: CellEdit, old: Optional[dict]) -> dict:
    nf = edit.number_format or (old or {}).get("nf", "General")
    if edit.kind == "formula":
        if not (isinstance(edit.value, str) and edit.value.startswith("=")):
            raise ValueError(f"formula edit for {edit.sheet}!{edit.cell} must start with '='")
        return {"t": "f", "v": edit.value, "nf": nf}
    if edit.kind == "number":
        return {"t": "n", "v": _canon_number(edit.value), "nf": nf}
    if edit.kind == "text":
        return {"t": "s", "v": str(edit.value), "nf": nf}
    raise ValueError(f"unknown edit kind {edit.kind!r}")


def _table_repr(ws, t) -> dict:
    ti = t.tableStyleInfo
    cols = [[c.name, c.totalsRowFunction,
             (getattr(c.calculatedColumnFormula, "attr_text", None) or str(c.calculatedColumnFormula))
             if c.calculatedColumnFormula is not None else None] for c in t.tableColumns]
    from openpyxl.utils import range_boundaries  # noqa: PLC0415
    min_col, min_row, max_col, _ = range_boundaries(t.ref)
    hdr = t.headerRowCount if t.headerRowCount is not None else 1
    header_cells = [str(ws.cell(min_row, c).value) for c in range(min_col, max_col + 1)] if hdr else []
    return {"ref": t.ref, "display_name": t.displayName, "autofilter": t.autoFilter.ref if t.autoFilter else None,
            "header_rows": hdr, "totals_rows": t.totalsRowCount or 0, "columns": cols, "header_cells": header_cells,
            "style": [ti.name, ti.showFirstColumn, ti.showLastColumn, ti.showRowStripes, ti.showColumnStripes]
            if ti is not None else None}


def snapshot_workbook(wb) -> dict:
    """Canonical, comparable description of a workbook loaded WITH formulas."""
    from openpyxl.utils import column_index_from_string, get_column_letter  # noqa: PLC0415 - optional dependency
    snap: dict = {"sheets": [], "cells": {}, "widths": {}, "merged": {}, "freeze": {}, "names": {}, "state": {},
            "validations": {}, "condfmt": {}, "tables": {}}
    for ws in wb.worksheets:
        n = ws.title
        snap["sheets"].append(n)
        snap["state"][n] = ws.sheet_state
        cells = {}
        for row in ws.iter_rows():
            for c in row:
                r = _cell_repr(c)
                if r is not None:
                    cells[c.coordinate] = r
        snap["cells"][n] = cells
        widths: dict = {}
        for key, d in ws.column_dimensions.items():
            if d.width is None and not d.hidden:
                continue
            lo = d.min or column_index_from_string(key)
            hi = d.max or lo
            for idx in range(lo, hi + 1):
                widths[get_column_letter(idx)] = [d.width, bool(d.hidden)]
        snap["widths"][n] = dict(sorted(widths.items()))
        snap["merged"][n] = sorted(str(r) for r in ws.merged_cells.ranges)
        snap["freeze"][n] = ws.freeze_panes
        snap["validations"][n] = sorted(([str(v.sqref), v.type, v.operator, v.formula1, v.formula2,
                                          bool(v.allow_blank)] for v in ws.data_validations.dataValidation), key=str)
        snap["condfmt"][n] = sorted(([str(cf.sqref), r.type, r.operator, list(r.formula or []), r.priority]
                                     for cf in ws.conditional_formatting for r in cf.rules), key=str)
        snap["tables"][n] = {t.name: _table_repr(ws, t) for t in ws.tables.values()}
    snap["names"] = {k: v.attr_text for k, v in sorted(wb.defined_names.items())}
    for ws in wb.worksheets:
        for k, v in sorted(ws.defined_names.items()):
            snap["names"][f"{ws.title}!{k}"] = v.attr_text
    return snap


def diff_snapshots(expected: dict, actual: dict, *, limit: int = 50) -> List[str]:
    out: List[str] = []
    if expected["sheets"] != actual["sheets"]:
        out.append(f"sheets {expected['sheets']} != {actual['sheets']}")
    for sheet in expected["sheets"]:
        if sheet not in actual["cells"]:
            continue
        e, a = expected["cells"][sheet], actual["cells"][sheet]
        for ref in sorted(set(e) | set(a)):
            if e.get(ref) != a.get(ref):
                out.append(f"{sheet}!{ref}: expected {e.get(ref)} got {a.get(ref)}")
        for key in ("widths", "merged", "freeze", "state", "validations", "condfmt", "tables"):
            if expected[key].get(sheet) != actual[key].get(sheet):
                out.append(f"{sheet}: {key} expected {expected[key].get(sheet)} got {actual[key].get(sheet)}")
    for sheet, tabs in actual.get("tables", {}).items():          # header cells must equal the table's column names
        for name, t in tabs.items():
            if t["header_rows"] and [c[0] for c in t["columns"]] != t["header_cells"]:
                out.append(f"{sheet}: table {name} header cells {t['header_cells']} != columns "
                           f"{[c[0] for c in t['columns']]}")
    if expected["names"] != actual["names"]:
        out.append(f"defined names expected {expected['names']} got {actual['names']}")
    return out[:limit]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class WriteReport:
    ok: bool
    path: str
    sha256_before: str = ""
    sha256_after: str = ""
    backup: str = ""
    edits_applied: int = 0
    mismatches: List[str] = field(default_factory=list)
    parts_dropped: List[str] = field(default_factory=list)
    formula_cells: int = 0
    formula_cells_without_cached_value: int = 0
    snapshot: dict = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    calculation: Optional["CalcReport"] = None     # None = no calculation check was requested (NOT "verified")


@dataclass
class RecalcResult:
    available: bool
    reason: str = ""
    values: Dict[str, Dict[str, Any]] = field(default_factory=dict)   # sheet -> ref -> computed value


# ── table helpers ───────────────────────────────────────────────────────────────────────────────────────
def _letter(idx: int) -> str:
    from openpyxl.utils import get_column_letter  # noqa: PLC0415
    return get_column_letter(idx)


def _coerce(v: Any) -> "tuple[str, Any]":
    if v is None:
        return "none", None
    if isinstance(v, bool):
        raise ExcelWriteRefused("boolean values are not supported in table rows; write text or a number")
    if isinstance(v, Formula):
        if not v.startswith("="):
            raise ExcelWriteRefused("a Formula value must start with '='")
        return "formula", str(v)
    if isinstance(v, (int, Decimal)):
        return "number", Decimal(v)
    if isinstance(v, float):
        return "number", Decimal(repr(v))
    if isinstance(v, str):
        return "text", v
    raise ExcelWriteRefused(f"unsupported table cell value {type(v).__name__}")


def _find_table(wb, name: str):
    for ws in wb.worksheets:
        for t in ws.tables.values():
            if t.name == name or t.displayName == name:
                return ws, t
    raise ExcelWriteRefused(f"no table named {name!r}")


def _geometry(t, n_rows: int, start: Optional[int]) -> dict:
    from openpyxl.utils import range_boundaries  # noqa: PLC0415
    min_col, min_row, max_col, max_row = range_boundaries(t.ref)
    hdr = t.headerRowCount if t.headerRowCount is not None else 1
    tot = t.totalsRowCount or 0
    first_data, last_data = min_row + hdr, max_row - tot
    n_existing = last_data - first_data + 1
    s = n_existing if start is None else start
    if not (0 <= s <= n_existing):
        raise ExcelWriteRefused(f"start {start} is outside the table's {n_existing} data row(s)")
    extra = max(0, s + n_rows - n_existing)
    return {"min_col": min_col, "min_row": min_row, "max_col": max_col, "max_row": max_row, "hdr": hdr, "tot": tot,
            "first_data": first_data, "last_data": last_data, "n_existing": n_existing, "start": s, "extra": extra,
            "new_max_row": max_row + extra}


def _check_room(ws, t, g: dict, wb) -> None:
    """Refuse an extension that would run into another table, a merged range, or any non-empty cell."""
    from openpyxl.utils import range_boundaries  # noqa: PLC0415
    lo_r, hi_r = g["max_row"] + 1, g["new_max_row"]
    for other in ws.tables.values():
        if other is t:
            continue
        c0, r0, c1, r1 = range_boundaries(other.ref)
        if not (c1 < g["min_col"] or c0 > g["max_col"] or r1 < lo_r or r0 > hi_r):
            raise ExcelWriteRefused(f"extending {t.name} would overlap table {other.name} ({other.ref})")
    for mr in ws.merged_cells.ranges:
        if not (mr.max_col < g["min_col"] or mr.min_col > g["max_col"] or mr.max_row < lo_r or mr.min_row > hi_r):
            raise ExcelWriteRefused(f"extending {t.name} would overlap merged range {mr}")
    for r in range(lo_r, hi_r + 1):
        for c in range(g["min_col"], g["max_col"] + 1):
            cell = ws._cells.get((r, c))
            if cell is not None and cell.value is not None:
                raise ExcelWriteRefused(f"extending {t.name} would overwrite non-empty cell {ws.title}!{_letter(c)}{r}")


def _table_header_cells(snap: dict) -> Dict[Tuple[str, str], str]:
    from openpyxl.utils import range_boundaries  # noqa: PLC0415
    out: Dict[Tuple[str, str], str] = {}
    for sheet, tabs in snap["tables"].items():
        for name, t in tabs.items():
            if t["header_rows"]:
                c0, r0, c1, _ = range_boundaries(t["ref"])
                for c in range(c0, c1 + 1):
                    out[(sheet, f"{_letter(c)}{r0}")] = name
    return out


def _structured_refs(wb, t, col: str) -> List[str]:
    """Every place that references ``t[col]`` structurally (cell formulas, defined names, table calculated
    columns, data validations, conditional formats). Returns human-readable locations."""
    pat = re.compile(re.escape(t.name) + r"\[")
    needles = (f"[{col}]", f"@{col}")

    def scan(where: str, text: Any) -> List[str]:
        out = []
        if not isinstance(text, str):
            return out
        for m in pat.finditer(text):
            depth, j = 0, m.end() - 1
            while j < len(text):
                depth += (text[j] == "[") - (text[j] == "]")
                if depth == 0:
                    break
                j += 1
            expr = text[m.end() - 1:j + 1]
            if any(n in expr for n in needles):
                out.append(f"{where}: {t.name}{expr}")
        return out
    hits: List[str] = []
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                if c.data_type == "f":
                    hits += scan(f"{ws.title}!{c.coordinate}", c.value)
        for dv in ws.data_validations.dataValidation:
            hits += scan(f"{ws.title} validation", dv.formula1) + scan(f"{ws.title} validation", dv.formula2)
        for cf in ws.conditional_formatting:
            for r in cf.rules:
                for f in (r.formula or []):
                    hits += scan(f"{ws.title} conditional format", f)
        for tb in ws.tables.values():
            for c in tb.tableColumns:
                cf = c.calculatedColumnFormula
                if cf is not None:
                    hits += scan(f"table {tb.name} column {c.name}", getattr(cf, "attr_text", None) or str(cf))
    for k, v in wb.defined_names.items():
        hits += scan(f"name {k}", v.attr_text)
    for ws in wb.worksheets:
        for k, v in ws.defined_names.items():
            hits += scan(f"name {ws.title}!{k}", v.attr_text)
    return hits


@dataclass
class CellCheck:
    """One formula cell. ``formula_preserved`` / ``cached_value`` / ``calculation`` are deliberately separate:
    preserved text is not a value, a cached value is not a verified one, and only ``verified`` means a spreadsheet
    engine's result equalled an exact computation made outside the workbook."""
    sheet: str
    ref: str
    formula: str
    formula_preserved: bool
    cached_value: str                       # "absent" | "present (written by a spreadsheet application, not verified)"
    calculation: str                        # verified | mismatch | not_verified | not_checked
    expected: Any = None
    calculated: Any = None
    detail: str = ""


@dataclass
class CalcReport:
    status: str                             # verified | partially_verified | mismatch | not_verified
    mechanism: str
    reason: str = ""
    cells: List[CellCheck] = field(default_factory=list)

    def count(self, state: str) -> int:
        return sum(1 for c in self.cells if c.calculation == state)

    def summary(self) -> str:
        return (f"{self.status}: {self.count('verified')} verified, {self.count('mismatch')} mismatch, "
                f"{self.count('not_checked')} not checked, {self.count('not_verified')} not verified "
                f"of {len(self.cells)} formula cell(s) [{self.mechanism}]" + (f"; {self.reason}" if self.reason else ""))


# ── the connector ───────────────────────────────────────────────────────────────────────────────────────
class ExcelWorkbookConnector:
    def __init__(self, root: "str | os.PathLike", *, max_bytes: int = DEFAULT_MAX_BYTES, keep_backup: bool = True,
                 soffice: Optional[str] = None,
                 soffice_runner: Optional[Callable[[Sequence[str]], int]] = None):
        self.root = Path(os.path.realpath(root))
        if not self.root.is_dir():
            raise ExcelPathRefused(f"allow-listed directory does not exist: {root}")
        self.max_bytes = max_bytes
        self.keep_backup = keep_backup
        self._soffice = soffice
        self._runner = soffice_runner

    # ── path policy ──
    def resolve(self, path: "str | os.PathLike", *, must_exist: bool = True, write: bool = False) -> Path:
        raw = Path(path)
        cand = raw if raw.is_absolute() else self.root / raw
        if ".." in cand.parts:
            raise ExcelPathRefused("path traversal ('..') is not allowed")
        if cand.suffix.lower() != ".xlsx":
            raise ExcelPathRefused(f"only .xlsx workbooks are handled (got {cand.suffix or 'no extension'!r})")
        real = Path(os.path.realpath(cand))
        try:
            real.relative_to(self.root)
        except ValueError:
            raise ExcelPathRefused("path resolves outside the allow-listed directory") from None
        if write and cand.is_symlink():
            raise ExcelPathRefused("refusing to write through a symlink")
        if must_exist:
            if not real.is_file():
                raise ExcelPathRefused(f"no such workbook: {path}")
            if real.stat().st_size > self.max_bytes:
                raise ExcelPathRefused(f"workbook exceeds {self.max_bytes} bytes")
        return real

    def _inspect_zip(self, real: Path) -> List[str]:
        """Part names; refuses encrypted (non-zip) files, zip bombs and hostile member names."""
        if not zipfile.is_zipfile(real):
            raise ExcelPathRefused("not a valid .xlsx package (encrypted or corrupt?)")
        with zipfile.ZipFile(real) as z:
            infos = z.infolist()
            if len(infos) > MAX_PARTS or sum(i.file_size for i in infos) > MAX_UNCOMPRESSED:
                raise ExcelPathRefused("workbook package is implausibly large (zip bomb guard)")
            for i in infos:
                if i.filename.startswith("/") or ".." in i.filename.split("/"):
                    raise ExcelPathRefused("hostile member name in package")
            return sorted(i.filename for i in infos if not i.filename.endswith("/"))

    @staticmethod
    def lossy_parts(parts: Sequence[str]) -> List[str]:
        return [p for p in parts if p.startswith(LOSSY_PREFIXES)]

    def _load(self, real: Path, *, data_only: bool = False):
        return _openpyxl().load_workbook(real, data_only=data_only, keep_vba=False, keep_links=True)

    # ── reads ──
    def inspect(self, path) -> dict:
        real = self.resolve(path)
        parts = self._inspect_zip(real)
        wb = self._load(real)
        return {"path": str(real.relative_to(self.root)), "sheets": wb.sheetnames, "defined_names": list(wb.defined_names),
                "lossy_parts": self.lossy_parts(parts), "size": real.stat().st_size, "sha256": _sha256(real)}

    def snapshot(self, path) -> dict:
        real = self.resolve(path)
        self._inspect_zip(real)
        return snapshot_workbook(self._load(real))

    def read(self, path, sheet: Optional[str] = None, cell_range: Optional[str] = None, *, values: bool = False) -> dict:
        """Read cells WITH formulas (strings starting '='). ``values=True`` also returns the cached values from the
        last time a spreadsheet application saved the file, and lists the formula cells that have none."""
        real = self.resolve(path)
        self._inspect_zip(real)
        wb = self._load(real)
        names = [sheet] if sheet else wb.sheetnames
        out: dict = {"sheets": {}, "formula_cells_without_cached_value": []}
        cached_wb = self._load(real, data_only=True) if values else None
        for n in names:
            if n not in wb.sheetnames:
                raise ExcelPathRefused(f"no sheet {n!r}")
            ws = wb[n]
            if cell_range:
                got = ws[cell_range]
                rows = ((got,),) if not isinstance(got, tuple) else got
            else:
                rows = ws.iter_rows()
            cells, cached = {}, {}
            for row in rows:
                for c in row:
                    r = _cell_repr(c)
                    if r is None:
                        continue
                    cells[c.coordinate] = {**r, "v": (c.value if r["t"] in ("f", "s") else _plain(c.value))}
                    if cached_wb is not None and r["t"] == "f":
                        cv = cached_wb[n][c.coordinate].value
                        if cv is None:
                            out["formula_cells_without_cached_value"].append(f"{n}!{c.coordinate}")
                        else:
                            cached[c.coordinate] = _plain(cv)
            out["sheets"][n] = {"cells": cells, **({"cached": cached} if values else {})}
        return out

    # ── writes ──
    def _require_envelope(self, envelope: Optional[object], what: str) -> None:
        if envelope is None:
            raise ExcelWriteRefused(f"execution envelope required for a consequential (write) action: {what}")

    def _open_for_write(self, path, allow_lossy: bool):
        real = self.resolve(path, write=True)
        parts_before = self._inspect_zip(real)
        lossy = self.lossy_parts(parts_before)
        if lossy and not allow_lossy:
            raise ExcelLossyWorkbook(
                f"workbook contains parts openpyxl may drop or alter ({', '.join(lossy[:5])}...); "
                "refusing to rewrite it (pass allow_lossy=True to accept the loss)")
        before = snapshot_workbook(self._load(real))          # fresh, independent of the object we edit
        return real, parts_before, before, copy.deepcopy(before), self._load(real)   # formulas, never data_only

    def write_cells(self, path, edits: Sequence[CellEdit], *, envelope: Optional[GovernedEnvelope],
                    allow_lossy: bool = False, calc_check: bool = False) -> WriteReport:
        """Edit individual cells of an EXISTING workbook in place; everything not edited is kept. A table header
        cell cannot be edited here (use ``rename_table_column``, which refuses unsafe renames)."""
        self._require_envelope(envelope, "excel write_cells")
        if not edits:
            raise ExcelWriteRefused("no edits supplied")
        real, parts_before, before, expected, wb = self._open_for_write(path, allow_lossy)
        headers = _table_header_cells(before)
        for e in edits:
            if e.sheet not in wb.sheetnames:
                raise ExcelWriteRefused(f"no sheet {e.sheet!r}")
            ws = wb[e.sheet]
            if (e.sheet, e.cell.upper()) in headers:
                raise ExcelWriteRefused(f"{e.sheet}!{e.cell} is the header of table {headers[(e.sheet, e.cell.upper())]}: "
                                        "use rename_table_column (it refuses renames that break structured references)")
            old = expected["cells"][e.sheet].get(e.cell.upper())
            rep = _edit_repr(e, old)
            expected["cells"][e.sheet][e.cell.upper()] = rep
            c = ws[e.cell]
            if e.kind == "formula":
                c.value = e.value
            elif e.kind == "number":
                c.value = Decimal(str(e.value))
            else:
                c.value = str(e.value)
                c.data_type = "s"                              # text starting with '=' stays text
            if e.number_format:
                c.number_format = e.number_format
        return self._commit(real, wb, expected, parts_before, envelope_ok=True, edits=len(edits),
                            allow_lossy=allow_lossy, calc_check=calc_check)

    # ── structured tables (ListObjects) ──
    def list_tables(self, path) -> List[dict]:
        snap = self.snapshot(path)
        return [{"name": name, "sheet": sheet, "ref": t["ref"], "columns": [c[0] for c in t["columns"]],
                 "header_row": bool(t["header_rows"]), "totals_row": bool(t["totals_rows"]),
                 "autofilter": t["autofilter"], "style": t["style"]}
                for sheet, tabs in snap["tables"].items() for name, t in tabs.items()]

    def read_table(self, path, name: str) -> dict:
        """The table's data rows as ``{column: value}`` (formulas as '=' strings, numbers as Decimal); the totals
        row, if any, is returned separately."""
        real = self.resolve(path)
        self._inspect_zip(real)
        wb = self._load(real)
        ws, t = _find_table(wb, name)
        g = _geometry(t, 0, None)
        cols = [c.name for c in t.tableColumns]

        def row(r: int) -> dict:
            out = {}
            for j, col in enumerate(cols):
                c = ws.cell(r, g["min_col"] + j)
                out[col] = c.value if c.data_type in ("f", "s") else _plain(c.value)
            return out
        return {"name": t.name, "sheet": ws.title, "ref": t.ref, "columns": cols,
                "rows": [row(r) for r in range(g["first_data"], g["last_data"] + 1)],
                "totals": row(g["max_row"]) if g["tot"] else None}

    def write_table_rows(self, path, name: str, rows: Sequence[Mapping[str, Any]], *,
                         envelope: Optional[GovernedEnvelope], start: Optional[int] = None,
                         allow_lossy: bool = False, calc_check: bool = False) -> WriteReport:
        """Write ``rows`` (``{column header: value}``) into table ``name``. ``start=None`` appends after the last data
        row; ``start=i`` overwrites from data row ``i`` (0-based) and appends the rest. Appending EXTENDS the table
        ``ref`` and its autoFilter ref (a totals row is moved down); style info, header cells and defined names are
        kept. Values: ``str`` is text, ``int``/``Decimal`` a number, :class:`Formula` a formula, ``None`` blank. A new
        row's missing cells take the column's calculated-column formula if it has one. Refused: unknown columns,
        overlap with another table / merged cells / non-empty cells below the table."""
        self._require_envelope(envelope, "excel write_table_rows")
        if not rows:
            raise ExcelWriteRefused("no rows supplied")
        real, parts_before, before, expected, wb = self._open_for_write(path, allow_lossy)
        ws, t = _find_table(wb, name)
        cols = [c.name for c in t.tableColumns]
        for r in rows:
            bad = [k for k in r if k not in cols]
            if bad:
                raise ExcelWriteRefused(f"unknown column(s) {bad} for table {t.name}; columns are {cols}")
        g = _geometry(t, len(rows), start)
        sheet = ws.title
        ecells = expected["cells"][sheet]
        L = _letter
        if g["extra"]:
            _check_room(ws, t, g, wb)
            if g["tot"]:                                     # move the totals row down; formulas translated like Excel
                from openpyxl.formula.translate import Translator  # noqa: PLC0415
                src_row, dst_row = g["max_row"], g["new_max_row"]
                ws.move_range(f"{L(g['min_col'])}{src_row}:{L(g['max_col'])}{src_row}", rows=g["extra"], translate=True)
                for c in range(g["min_col"], g["max_col"] + 1):
                    old_ref, new_ref = f"{L(c)}{src_row}", f"{L(c)}{dst_row}"
                    rep0 = ecells.pop(old_ref, None)
                    if rep0 is not None:
                        if rep0["t"] == "f":
                            rep0 = {**rep0, "v": Translator(rep0["v"], origin=old_ref).translate_formula(new_ref)}
                        ecells[new_ref] = rep0
            t.ref = f"{L(g['min_col'])}{g['min_row']}:{L(g['max_col'])}{g['new_max_row']}"
            if t.autoFilter is not None:
                t.autoFilter.ref = f"{L(g['min_col'])}{g['min_row']}:{L(g['max_col'])}{g['new_max_row'] - g['tot']}"
            et = expected["tables"][sheet][t.name]
            et["ref"], et["autofilter"] = t.ref, (t.autoFilter.ref if t.autoFilter is not None else None)
        for i, row in enumerate(rows):
            r_no = g["first_data"] + g["start"] + i
            is_new = g["start"] + i >= g["n_existing"]
            for j, col in enumerate(t.tableColumns):
                c_no = g["min_col"] + j
                cell, ref = ws.cell(r_no, c_no), f"{L(c_no)}{r_no}"
                if is_new:
                    src = ws.cell(g["last_data"], c_no)
                    if src.has_style:
                        cell._style = copy.copy(src._style)   # same number format / fill / border as the row above
                    base_nf = (ecells.get(f"{L(c_no)}{g['last_data']}") or {}).get("nf", "General")
                else:
                    base_nf = (ecells.get(ref) or {}).get("nf", "General")
                if col.name in row:
                    kind, val = _coerce(row[col.name])
                elif is_new and col.calculatedColumnFormula is not None:
                    ftxt = getattr(col.calculatedColumnFormula, "attr_text", None) or str(col.calculatedColumnFormula)
                    kind, val = "formula", "=" + ftxt.lstrip("=")
                elif is_new:
                    kind, val = "none", None
                else:
                    continue                                     # an overwritten row keeps cells it was not given
                if kind in ("formula", "number"):
                    cell.value = val
                elif kind == "text":
                    cell.value = val
                    cell.data_type = "s"
                else:
                    cell.value = None
                if kind == "formula":
                    ecells[ref] = {"t": "f", "v": val, "nf": base_nf}
                elif kind == "number":
                    ecells[ref] = {"t": "n", "v": _canon_number(val), "nf": base_nf}
                elif kind == "text":
                    ecells[ref] = {"t": "s", "v": val, "nf": base_nf}
                elif base_nf == "General":
                    ecells.pop(ref, None)
                else:
                    ecells[ref] = {"t": "blank", "v": "", "nf": base_nf}
        return self._commit(real, wb, expected, parts_before, envelope_ok=True, edits=len(rows),
                            allow_lossy=allow_lossy, calc_check=calc_check)

    def rename_table_column(self, path, name: str, old: str, new: str, *, envelope: Optional[GovernedEnvelope],
                            allow_lossy: bool = False) -> WriteReport:
        """Rename a table column header. REFUSED when any formula, defined name, validation, conditional format or
        calculated column in the workbook references the old name through a structured reference (``Table[Col]``),
        because that would silently break it; also refused for a duplicate/empty/non-text new name."""
        self._require_envelope(envelope, "excel rename_table_column")
        real, parts_before, _before, expected, wb = self._open_for_write(path, allow_lossy)
        ws, t = _find_table(wb, name)
        cols = [c.name for c in t.tableColumns]
        if old not in cols:
            raise ExcelWriteRefused(f"table {t.name} has no column {old!r}")
        if not isinstance(new, str) or not new.strip() or new in cols:
            raise ExcelWriteRefused(f"new column name {new!r} is empty, not text, or already used in {t.name}")
        hits = _structured_refs(wb, t, old)
        if hits:
            raise ExcelWriteRefused(f"renaming {old!r} would break structured references: {hits[:5]}")
        if not (t.headerRowCount if t.headerRowCount is not None else 1):
            raise ExcelWriteRefused(f"table {t.name} has no header row")
        g = _geometry(t, 0, None)
        idx = cols.index(old)
        cell = ws.cell(g["min_row"], g["min_col"] + idx)
        nf = cell.number_format
        cell.value = new
        cell.data_type = "s"
        t.tableColumns[idx].name = new
        et = expected["tables"][ws.title][t.name]
        et["columns"][idx][0] = new
        et["header_cells"][idx] = new
        expected["cells"][ws.title][f"{_letter(g['min_col'] + idx)}{g['min_row']}"] = {"t": "s", "v": new, "nf": nf}
        return self._commit(real, wb, expected, parts_before, envelope_ok=True, edits=1, allow_lossy=allow_lossy)

    def save_new(self, path, wb, *, envelope: Optional[GovernedEnvelope], overwrite: bool = False) -> WriteReport:
        """Write a workbook built in memory (e.g. by the payout workbook builder) to ``path``."""
        self._require_envelope(envelope, "excel save_new")
        real = self.resolve(path, must_exist=False, write=True)
        if real.exists() and not overwrite:
            raise ExcelWriteRefused(f"{real.name} exists; pass overwrite=True to replace it (a backup is kept)")
        parts_before = self._inspect_zip(real) if real.exists() else []
        return self._commit(real, wb, snapshot_workbook(wb), parts_before, envelope_ok=True, edits=0,
                            allow_lossy=True)

    # seams for failure-injection tests
    def _save(self, wb, tmp: Path) -> None:
        wb.save(tmp)

    def _replace(self, src: Path, dst: Path) -> None:
        os.replace(src, dst)

    def _commit(self, real: Path, wb, expected: dict, parts_before: Sequence[str], *, envelope_ok: bool, edits: int,
                allow_lossy: bool, calc_check: bool = False) -> WriteReport:
        assert envelope_ok
        existed = real.exists()
        sha_before = _sha256(real) if existed else ""
        tmp = real.with_name(f".{real.stem}.tmp-{uuid.uuid4().hex[:8]}.xlsx")   # openpyxl needs the suffix
        try:
            self._save(wb, tmp)
            # independent verification of the temp file BEFORE it can replace anything
            mism = diff_snapshots(expected, snapshot_workbook(self._load(tmp)))
            parts_after = self._inspect_zip(tmp)
            dropped = [p for p in parts_before if p not in parts_after and not p.startswith(_BENIGN_DROPS)
                       and not p.endswith(".rels")]
            if mism:
                raise ExcelVerificationFailed("write-back verification failed; original left untouched", mism)
            if dropped and not allow_lossy:
                raise ExcelVerificationFailed(f"package parts disappeared: {dropped}; original left untouched")
            sha_tmp = _sha256(tmp)
            backup = ""
            if existed and self.keep_backup:
                backup_path = real.with_name(f"{real.name}.bak-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{sha_before[:8]}")
                shutil.copy2(real, backup_path)
                backup = str(backup_path.relative_to(self.root))
            self._replace(tmp, real)
        finally:
            if tmp.exists():
                tmp.unlink()
        sha_after = _sha256(real)
        final = snapshot_workbook(self._load(real))
        mism = diff_snapshots(expected, final)
        if sha_after != sha_tmp or mism:
            raise ExcelVerificationFailed("post-replace verification failed", mism or ["file hash changed after replace"])
        cached = self._load(real, data_only=True)
        n_f = n_missing = 0
        for ws in self._load(real).worksheets:
            for row in ws.iter_rows():
                for c in row:
                    if c.data_type == "f":
                        n_f += 1
                        if cached[ws.title][c.coordinate].value is None:
                            n_missing += 1
        notes = []
        if n_missing:
            notes.append(f"{n_missing} formula cell(s) have no cached value: openpyxl does not compute formulas; "
                         "open the file in Excel/LibreOffice (or use recalculate() to verify) to populate them")
        rep = WriteReport(ok=True, path=str(real.relative_to(self.root)), sha256_before=sha_before,
                          sha256_after=sha_after, backup=backup, edits_applied=edits, mismatches=[],
                          parts_dropped=dropped, formula_cells=n_f, formula_cells_without_cached_value=n_missing,
                          snapshot=final, notes=notes)
        if n_f:
            notes.append(f"{n_f} formula cell(s) preserved as formulas (verified by re-open); this is NOT a calculation check")
        if calc_check:
            rep.calculation = self.verify_calculation(real)
            notes.append("calculation check: " + rep.calculation.summary())
        elif n_f:
            notes.append("calculation not verified (no calc_check requested)")
        return rep

    # ── independent verification ──
    def verify(self, path, expected_snapshot: dict) -> List[str]:
        """Re-open the file fresh and return the differences from ``expected_snapshot`` (empty = identical)."""
        return diff_snapshots(expected_snapshot, self.snapshot(path))

    # ── optional recalculation (verification only; never replaces the file) ──
    def verify_calculation(self, path, *, expected: Optional[Mapping[str, Mapping[str, Any]]] = None,
                           tolerance: Decimal = Decimal("1e-9")) -> CalcReport:
        """Independent CALCULATION check (formula preservation is not calculation; openpyxl has no calc engine).

        Mechanism: headless LibreOffice recalculates a TEMPORARY COPY (the file is never replaced) and its values are
        compared cell by cell with an exact ``Decimal`` computation made OUTSIDE the workbook: ``expected`` if given
        (``{sheet: {ref: value}}``, e.g. from a manifest), else ``excel_formula_eval``. Without LibreOffice every
        formula cell is ``not_verified`` and the status is ``not_verified`` with the reason; it never passes by default.
        Not covered: functions the evaluator lacks (``not_checked`` unless ``expected`` is given), Excel-only or
        volatile functions, external links, and table structured references (LibreOffice resolves them only in
        part; the evaluator refuses them)."""
        real = self.resolve(path)
        snap = self.snapshot(path)
        cached_wb = self._load(real, data_only=True)
        mech = "libreoffice-headless recalculation vs " + ("caller-supplied expected values" if expected is not None
                                                           else "exact Decimal evaluator (excel_formula_eval)")
        fcells = [(sh, ref, c["v"]) for sh, d in snap["cells"].items() for ref, c in d.items() if c["t"] == "f"]
        exp = expected if expected is not None else evaluate_workbook(formulas_for_evaluator(snap), strict=False)
        rec = self.recalculate(real)
        out: List[CellCheck] = []
        for sh, ref, f in fcells:
            cv = cached_wb[sh][ref].value
            cached = "absent" if cv is None else "present (written by a spreadsheet application, not verified)"
            e = exp.get(sh, {}).get(ref)
            chk = CellCheck(sh, ref, f, True, cached, "not_verified", expected=e)
            if not rec.available:
                chk.detail = rec.reason
            elif e is None or isinstance(e, CellNotEvaluated):
                chk.calculation = "not_checked"
                chk.detail = e.reason if isinstance(e, CellNotEvaluated) else "no expected value supplied"
            else:
                got = rec.values.get(sh, {}).get(ref)
                chk.calculated = got
                if isinstance(e, Decimal) and isinstance(got, Decimal) and not isinstance(got, bool):
                    ok = abs(e - got) <= tolerance
                else:
                    ok = (isinstance(e, bool) == isinstance(got, bool)) and e == got
                chk.calculation = "verified" if ok else "mismatch"
                chk.detail = "" if ok else f"expected {e!r}, LibreOffice computed {got!r}"
            out.append(chk)
        rep = CalcReport("not_verified", mech, "" if rec.available else rec.reason, out)
        if not out:
            rep.reason = rep.reason or "no formula cells"
        elif rep.count("mismatch"):
            rep.status = "mismatch"
        elif rep.count("verified") and not rep.count("not_checked"):
            rep.status = "verified"
        elif rep.count("verified"):
            rep.status = "partially_verified"
        return rep

    def recalculate(self, path, *, timeout: int = 120) -> RecalcResult:
        real = self.resolve(path)
        exe = self._soffice or shutil.which("soffice") or shutil.which("libreoffice")
        if exe is None and self._runner is None:
            return RecalcResult(False, "LibreOffice (soffice) is not installed; formula values cannot be computed here")
        with tempfile.TemporaryDirectory(prefix="xlsx-recalc-") as td:
            src = Path(td) / "in" / real.name
            outdir = Path(td) / "out"
            src.parent.mkdir()
            outdir.mkdir()
            shutil.copy2(real, src)
            cmd = [exe or "soffice", "--headless", "--norestore", "--nologo", "--nofirststartwizard",
                   f"-env:UserInstallation=file://{Path(td) / 'lo_profile'}",
                   "--convert-to", "xlsx", "--outdir", str(outdir), str(src)]
            try:
                # the engine opens a document it did not write: allowlisted environment, never this process's secrets
                rc = self._runner(cmd) if self._runner else subprocess.run(
                    cmd, capture_output=True, timeout=timeout, check=False,
                    env=child_environment(passthrough=configured_passthrough("SOFFICE"))).returncode
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                return RecalcResult(False, f"LibreOffice failed to run: {e}")
            produced = outdir / real.name
            if rc != 0 or not produced.is_file():
                return RecalcResult(False, f"LibreOffice did not produce a recalculated copy (exit {rc})")
            wb = _openpyxl().load_workbook(produced, data_only=True)
            vals = {ws.title: {c.coordinate: _plain(c.value) for row in ws.iter_rows() for c in row
                               if c.value is not None} for ws in wb.worksheets}
            return RecalcResult(True, "recalculated by LibreOffice on a temporary copy", vals)


def _plain(v: Any) -> Any:
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return Decimal(str(v))
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def formulas_for_evaluator(snapshot: dict) -> Dict[str, Dict[str, Any]]:
    """Snapshot -> ``{sheet: {ref: value}}`` for ``excel_formula_eval.evaluate_workbook``: formulas stay '='
    strings; text that starts with '=' is wrapped so it is never evaluated."""
    out: Dict[str, Dict[str, Any]] = {}
    for sheet, cells in snapshot["cells"].items():
        out[sheet] = {}
        for ref, c in cells.items():
            if c["t"] == "f":
                out[sheet][ref] = c["v"]
            elif c["t"] == "n":
                out[sheet][ref] = Decimal(c["v"])
            elif c["t"] == "s":
                out[sheet][ref] = Literal(c["v"])
    return out


# ── AdapterPort-shaped wrapper (same shape as the Microsoft / LibreOffice adapters) ─────────────────────
class ExcelWorkbookAdapter:
    """``excel`` provider, LOCAL: ``sheet.read`` (no envelope) and ``sheet.write`` (envelope required).
    Request: ``{"path", "sheet", "range"}`` for reads; ``{"path", "edits": [{"sheet","cell","kind","value",
    "number_format"?}]}`` for writes. No credentials, no cloud."""

    provider = "excel"

    def __init__(self, connector: ExcelWorkbookConnector):
        self.connector = connector

    def capabilities(self) -> Tuple[AppCapability, ...]:
        return tuple(AppCapability(n, write=d["write"], tier=d["tier"]) for n, d in CAPABILITY_DECLARATIONS.items())

    def connect(self, config: Any, credential_ref: str = "") -> DocConnection:
        try:
            _openpyxl()
        except ExcelUnavailable as e:
            return DocConnection(self.provider, False, str(e))
        return DocConnection(self.provider, True, f"local files under {self.connector.root}")

    def health(self) -> DocHealth:
        c = self.connect(None)
        return DocHealth(c.connected, c.detail)

    def execute(self, capability: str, request: Any, envelope: Optional[object]) -> DocResult:
        req: Dict[str, Any] = dict(request or {})
        decl = CAPABILITY_DECLARATIONS.get(capability)
        if decl is None:
            return DocResult(False, capability, error=f"excel does not implement {capability!r}")
        if decl["write"] and envelope is None:
            return DocResult(False, capability,
                             error="execution envelope required for a consequential (write) capability")
        c, path = self.connector, req.get("path", "")
        try:
            if capability == DocCapability.SHEET_READ.value:
                data = c.read(path, req.get("sheet"), req.get("range"), values=bool(req.get("values")))
                return DocResult(True, capability, provider_object_id=f"xlsx:{path}:{req.get('sheet', '')}",
                                 data={"sheets": {s: {"cells": {k: _jsonable(v) for k, v in d["cells"].items()}}
                                                  for s, d in data["sheets"].items()}})
            if capability == DocCapability.SHEET_WRITE.value:
                edits = [CellEdit(e["sheet"], e["cell"], e["kind"], e["value"], e.get("number_format"))
                         for e in req.get("edits", [])]
                rep = c.write_cells(path, edits, envelope=envelope,  # type: ignore[arg-type]
                                    allow_lossy=bool(req.get("allow_lossy")), calc_check=bool(req.get("calc_check")))
                return DocResult(True, capability, provider_object_id=f"xlsx:{path}:{edits[0].sheet}",
                                 data=_report_data(rep))
            if capability == "table.list":
                return DocResult(True, capability, provider_object_id=f"xlsx:{path}:", data={"tables": c.list_tables(path)})
            if capability == "table.read":
                t = c.read_table(path, req["table"])
                return DocResult(True, capability, provider_object_id=f"xlsx:{path}:{t['sheet']}",
                                 data={**t, "rows": [_jsonable(r) for r in t["rows"]],
                                       "totals": _jsonable(t["totals"]) if t["totals"] else None})
            if capability == "table.write":
                rows = [{k: _row_value(v) for k, v in r.items()} for r in req["rows"]]
                rep = c.write_table_rows(path, req["table"], rows, envelope=envelope,  # type: ignore[arg-type]
                                         start=req.get("start"), allow_lossy=bool(req.get("allow_lossy")),
                                         calc_check=bool(req.get("calc_check")))
                return DocResult(True, capability, provider_object_id=f"xlsx:{path}:{req['table']}",
                                 data=_report_data(rep))
            if capability == "workbook.verify_calculation":
                cr = c.verify_calculation(path)
                return DocResult(cr.status == "verified", capability, provider_object_id=f"xlsx:{path}:",
                                 data={"status": cr.status, "mechanism": cr.mechanism, "reason": cr.reason,
                                       "summary": cr.summary(),
                                       "cells": [{"sheet": x.sheet, "ref": x.ref, "calculation": x.calculation,
                                                  "cached_value": x.cached_value, "detail": x.detail} for x in cr.cells]},
                                 error="" if cr.status == "verified" else f"calculation {cr.status}: {cr.reason}")
        except ExcelError as e:
            return DocResult(False, capability, error=f"{type(e).__name__}: {e}")
        except (KeyError, ValueError, TypeError) as e:
            return DocResult(False, capability, error=f"invalid request: {e}")
        return DocResult(False, capability, error=f"excel does not implement {capability!r}")

    def observe(self, resource_ref: str) -> DocObservation:
        kind, _, rest = (resource_ref or "").partition(":")
        if kind != "xlsx":
            return DocObservation(resource_ref, found=False)
        path, _, sheet = rest.rpartition(":")
        try:
            info = self.connector.inspect(path)
        except ExcelError:
            return DocObservation(resource_ref, found=False)
        return DocObservation(resource_ref, found=(not sheet or sheet in info["sheets"]),
                              data={"sha256": info["sha256"]})


def _row_value(v: Any) -> Any:
    """Request JSON -> table cell value: plain strings are TEXT; ``{"number": "12.50"}`` and
    ``{"formula": "=A1+1"}`` are explicit; ``None`` is blank."""
    if isinstance(v, dict) and "number" in v:
        return Decimal(str(v["number"]))
    if isinstance(v, dict) and "formula" in v:
        return Formula(v["formula"])
    if isinstance(v, (str, type(None), int)) and not isinstance(v, bool):
        return v
    raise ValueError(f"unsupported row value {v!r}")


def _report_data(rep: WriteReport) -> dict:
    return {"sha256_after": rep.sha256_after, "backup": rep.backup, "edits": rep.edits_applied, "notes": rep.notes,
            "formula_cells": rep.formula_cells, "cached_value_absent": rep.formula_cells_without_cached_value,
            "calculation": rep.calculation.summary() if rep.calculation else "not verified (not requested)"}


def _jsonable(v: Mapping) -> dict:
    return {k: (str(x) if isinstance(x, Decimal) else x) for k, x in v.items()}
