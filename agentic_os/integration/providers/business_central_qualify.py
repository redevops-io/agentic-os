"""Live qualification runner for the Business Central provider — the thing that turns "fixture-verified" into a recorded
live result, if and only if the operator points it at an AUTHORISED, NON-PRODUCTION environment.

    python -m agentic_os.integration.providers.business_central_qualify probe
    python -m agentic_os.integration.providers.business_central_qualify plan   --run-id r1 --invoice OPEN-1 --amount 10000
    BC_QUALIFY_APPROVE_JOURNAL=<fp> BC_QUALIFY_APPROVE_PAYMENT=<fp> \\
    python -m agentic_os.integration.providers.business_central_qualify write  --run-id r1 --invoice OPEN-1 --amount 10000

* ``probe`` is read-only (plus one deliberately invalid write by the READER identity that must be refused with 403).
* ``plan`` prints the fingerprints an approval must cover; it writes nothing.
* ``write`` posts ONE tiny clearing entry and applies ONE payment, only when the matching ``BC_QUALIFY_APPROVE_*`` variable holds
  the fingerprint ``plan`` printed (the human approval) AND ``BC_QUALIFY_ALLOW_WRITE=sandbox``. Production is refused in the client.

It reads configuration through :meth:`BusinessCentralIntegrationProvider.from_env` (variable NAMES in that module's docstring);
secrets are read by the auth objects at use and never printed. The report is JSON on stdout and contains no credential.
Every step names the UNCONFIRMED point it settles. The report, not the code, is the evidence: file it with the run date.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional

from .. import accounting_contract as ac
from . import business_central_core as core
from .business_central import ACTION_JOURNAL, ACTION_PAYMENT, BusinessCentralIntegrationProvider, approve_fingerprints

Report = List[Dict[str, Any]]


def _step(rep: Report, step: str, status: str, detail: str = "", settles: str = "") -> None:
    rep.append({"step": step, "status": status, "detail": detail, **({"settles": settles} if settles else {})})


def _try(rep: Report, step: str, settles: str, fn: Callable[[], str]) -> bool:
    try:
        _step(rep, step, "PASS", fn(), settles)
        return True
    except core.BcError as e:
        _step(rep, step, "FAIL", f"{e.code}: {e.detail}", settles)
        return False


def probe(p: BusinessCentralIntegrationProvider) -> Report:
    rep: Report = []
    w, r = p._w, p._r
    _try(rep, "Q1 two distinct identities obtain tokens", "auth path (Entra client credentials or container basic)",
         lambda: f"writer={w.identity} reader={r.identity}; " + ("tokens issued" if (w.auth.headers() and r.auth.headers()) else ""))
    for name, client, res, custom in [("Q2a reader: salesInvoices", r, "salesInvoices", False), ("Q2b reader: generalLedgerEntries (standard v2.0)", r, "generalLedgerEntries", False),
                                      ("Q2c reader: custLedgerEntries (custom API)", r, "custLedgerEntries", True), ("Q2d reader: bankLedgerEntries (custom API)", r, "bankLedgerEntries", True),
                                      ("Q2e writer: journals", w, "journals", False)]:
        _try(rep, name, "entity availability / the ledger-entry gap", lambda c=client, x=res, cu=custom: f"{len(c.get(x, {'$top': 1}, custom=cu).get('value', []))} row(s) visible")
    def empty_batch() -> str:
        n = len(core._batch_lines(w, p._journal.batch_id))
        if n:
            raise core.BcError("conflict", f"{n} line(s) already in the journal batch; posting is batch-wide, so use an empty dedicated batch")
        return "journal batch is empty"
    _try(rep, "Q2f writer: dedicated journal batch exists and is empty", "batch-wide posting precondition", empty_batch)
    if p._payment is not None:
        _try(rep, "Q2g writer: customer payment journal readable", "customerPaymentJournals/customerPayments path",
             lambda: f"{len(core._payment_lines(w, p._payment.batch_id))} line(s) in the batch")

    def reader_cannot_write() -> str:
        try:
            r.post(f"journals({p._journal.batch_id})/journalLines", {"accountType": "G/L Account", "accountNumber": "__RDO_NO_SUCH_ACCOUNT__"})
        except core.BcError as e:
            if e.code == "permission_denied":
                return "reader refused with 403: read-only confirmed"
            raise core.BcError("conflict", f"the READER was not refused with 403 (got {e.code}): it may hold write permission; "
                                           "the request used a non-existent account so nothing was created") from None
        raise core.BcError("conflict", "the READER's write was accepted: it is not read-only. Fix the permission set before any write step")
    _try(rep, "Q3 reader identity is read-only", "independent read-back identity", reader_cannot_write)

    def filters() -> str:
        a = r.get("generalLedgerEntries", {"$top": 1, "$filter": core.odata_filter(("documentNumber", "startswith", core.DOC_PREFIX_CLEARING))})
        b = r.get("generalLedgerEntries", {"$top": 1, "$filter": core.odata_filter(("description", "contains", "rdo:"))})
        return f"startswith ok ({len(a['value'])} row), contains ok ({len(b['value'])} row)"
    _try(rep, "Q4 OData startswith/contains filters accepted", "UNCONFIRMED: filter support the provider's reads use", filters)
    return rep


def sample_plans(run_id: str, invoice: str, amount: int, *, home_currency: str, posting_date: str):
    payout = f"po_qualify_{run_id}"[:35]
    fields = {"id": f"je_{payout}", "payout": payout, "currency": home_currency, "amount": 9700,
              "components": [{"id": f"txn_{run_id}_ch", "type": "charge", "amount": 10000, "invoice_ref": ""},
                             {"id": f"txn_{run_id}_fee", "type": "fee", "amount": 300, "invoice_ref": ""}]}
    return (fields, core.plan_from_fields(fields, home_currency=home_currency, posting_date=posting_date),
            core.plan_payment({"id": f"pay_qualify_{run_id}", "invoice_ref": invoice, "amount": amount, "currency": home_currency},
                              home_currency=home_currency, posting_date=posting_date))


def plan_report(p: BusinessCentralIntegrationProvider, run_id: str, invoice: str, amount: int, date: str) -> Dict[str, Any]:
    _f, jp, pp = sample_plans(run_id, invoice, amount, home_currency=p._acc.home_currency, posting_date=date)
    return {"journal_fingerprint": jp.fingerprint(), "journal_document_number": jp.document_number,
            "payment_fingerprint": pp.fingerprint(), "payment_document_number": pp.document_number,
            "note": "approve exactly these by exporting BC_QUALIFY_APPROVE_JOURNAL / BC_QUALIFY_APPROVE_PAYMENT, then run 'write'"}


def write(p: BusinessCentralIntegrationProvider, run_id: str, invoice: str, amount: int, date: str, env: Mapping[str, str]) -> Report:
    rep: Report = []
    if env.get("BC_QUALIFY_ALLOW_WRITE") != "sandbox":
        _step(rep, "W0 write gate", "FAIL", "set BC_QUALIFY_ALLOW_WRITE=sandbox to acknowledge this is a non-production environment")
        return rep
    fields, jp, pp = sample_plans(run_id, invoice, amount, home_currency=p._acc.home_currency, posting_date=date)
    p._approval = approve_fingerprints(*[v for v in (env.get("BC_QUALIFY_APPROVE_JOURNAL", ""), env.get("BC_QUALIFY_APPROVE_PAYMENT", "")) if v])
    p._posting_date = date

    def journal() -> str:
        res = p.create_object("journal_entry", fields)
        f = res.fields
        return (f"posted={f['posted']} balanced={f['balanced']} debit={f['total_debit']} credit={f['total_credit']} created={f['created']} "
                f"doc={f['document_number']} (read back by {p._r.identity})")
    _run(rep, "W1 clearing entry posted and read back from G/L", "journal line sign, batch post action, G/L read-back", journal)
    if p._payment is not None:
        def pay() -> str:
            f = p.create_object("payment", {"id": pp.payment_id, "invoice_ref": invoice, "amount": amount, "currency": pp.currency}).fields
            return (f"route={p._payment.post_route} sign={p._payment.amount_sign} invoice {f['invoice_balance_before']}->{f['invoice_balance_after']} "
                    f"status={f['invoice_status']} doc={f['document_number']}")
        _run(rep, "W2 payment applied to the open invoice and proven", "customerPayment amount sign; whether journals/post covers the payment batch; appliesToInvoiceNumber", pay)
    return rep


def _run(rep: Report, step: str, settles: str, fn: Callable[[], str]) -> None:
    from ..provider import IntegrationError
    try:
        _step(rep, step, "PASS", fn(), settles)
    except IntegrationError as e:
        _step(rep, step, "FAIL", f"{e.code.value}: {e.detail}", settles)


def main(argv: Optional[List[str]] = None, *, provider: Optional[BusinessCentralIntegrationProvider] = None, env: Optional[Mapping[str, str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="business_central_qualify", description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=("probe", "plan", "write"))
    ap.add_argument("--run-id", default="r1")
    ap.add_argument("--invoice", default="")
    ap.add_argument("--amount", type=int, default=0, help="payment amount in minor units")
    ap.add_argument("--date", default="")
    a = ap.parse_args(argv)
    e = os.environ if env is None else env
    prov = provider or BusinessCentralIntegrationProvider.from_env(env=e)
    date = a.date or prov._today()
    if a.mode == "probe":
        out: Any = probe(prov)
    elif a.mode == "plan":
        out = plan_report(prov, a.run_id, a.invoice or "INVOICE", a.amount or 1, date)
    else:
        if not a.invoice or a.amount <= 0:
            print("write needs --invoice and --amount (minor units)", file=sys.stderr)
            return 2
        out = write(prov, a.run_id, a.invoice, a.amount, date, e)
    print(json.dumps(out, indent=2, default=str))
    return 0 if not isinstance(out, list) or all(s["status"] == "PASS" for s in out) else 1


if __name__ == "__main__":      # pragma: no cover
    sys.exit(main())
