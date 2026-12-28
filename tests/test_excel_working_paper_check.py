"""The payout working paper as a real .xlsx: governed save, read-back, independent Decimal calculation, LibreOffice recalculation (when installed),
approved edits. Fixture scenario; the file is a local export."""
from __future__ import annotations

import shutil

import pytest

pytest.importorskip("openpyxl", reason="optional extra: agentic-os[excel]")

from agentic_os.integration import stripe_sandbox_actual as sbx  # noqa: E402
from agentic_os.integration.experiments.excel_working_paper_check import verify_working_paper  # noqa: E402
from agentic_os.integration.experiments.payout_reconciliation_demo import run_demo  # noqa: E402

HAVE_SOFFICE = bool(shutil.which("soffice") or shutil.which("libreoffice"))


def test_working_paper_verifies_end_to_end(tmp_path):
    quiet = lambda s: None      # noqa: E731
    plan = run_demo(mode="fixture", write_workbook=False, out=quiet)
    done = run_demo(mode="fixture", approve=plan.fingerprint, write_workbook=False, out=quiet)
    rep = verify_working_paper(sbx.sandbox_actual_scenario(), done.outcome, plan.fingerprint, str(tmp_path), out=quiet)
    failed = [c for c in rep.checks if not c.passed]
    if HAVE_SOFFICE:
        assert not failed, [(c.name, c.detail) for c in failed]
        assert rep.calculation_status == "verified"
    else:                                                    # honest degradation: only the recalculation checks may fail, as not_verified
        assert {c.name.split(":")[0] for c in failed} <= {"recalculation by LibreOffice equals the exact evaluator on every formula cell",
                                                          "recalculation agrees after the edit"}
        assert rep.calculation_status == "not_verified"
    assert rep.figures["gross"] == "10000" and rep.figures["net"] == "9263.80" and rep.figures["difference"] == "736.20"
    assert rep.figures["tie_out"] == "TIED"
