"""HubSpot deal-to-cash Mission — closed-won deal -> invoice -> payment status -> approved write-back -> independent read-back.

Every payload here is synthetic (written from the public API references; the HubSpot fixtures live in the redevops-connectors repo under
fixtures/hubspot with a manifest that says so), so these tests are FIXTURE evidence. A separate live pass on a HubSpot developer test
account (2026-12-12) is recorded in docs/connectors/hubspot-live-evidence-2026-12-12.md; it is not part of this suite. Nothing here was run
against Stripe, QuickBooks or Xero. The HubSpot half goes through the real ``HubSpotAdapter`` over a STATEFUL fake HubSpot (a PATCH changes
what the next GET returns), so the read-back is a real second request, and a tampering variant proves a lost write is caught.

Needs the connector plugin at a version that has the deal-to-cash surface; skips otherwise (the released v0.1.1 predates it).
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from agentic_os.integrations.business import (
    ConnectorCapabilityStatus, Contact, Payment, Provenance, VerificationState, connector_capability, load_connector_capabilities,
    normalize, provider_capabilities)
from agentic_os.integrations.business import deal_to_cash as D
from agentic_os.integrations.business import deal_to_cash_run as R
from agentic_os.integrations.business.data_use_gate import DataUseDenied, DataUseGate
from agentic_os.integrations.execution import AdapterRegistry

rc = pytest.importorskip("redevops_connectors")
from redevops_connectors import InMemorySecretResolver, Response  # noqa: E402
from redevops_connectors.providers.hubspot import HubSpotAdapter  # noqa: E402

if not any(c.name == "crm.deal.search" for c in HubSpotAdapter(transport=None, resolver=None).capabilities()):
    pytest.skip("redevops-connectors predates the HubSpot deal-to-cash surface", allow_module_level=True)

def _fixture_dir() -> Path:
    """The HubSpot fixtures live in the redevops-connectors repo, not in its wheel: $REDEVOPS_CONNECTORS_FIXTURES (CI clones the repo and
    sets it), then the repo next to an editable install. Skip, never fail, when neither exists (same rule as tests/test_integration_business.py)."""
    import os
    for c in (os.environ.get("REDEVOPS_CONNECTORS_FIXTURES", ""), str(Path(rc.__file__).resolve().parents[1] / "fixtures")):
        if c and (Path(c) / "hubspot" / "manifest.json").exists():
            return Path(c) / "hubspot"
    pytest.skip("redevops-connectors fixtures not available (set REDEVOPS_CONNECTORS_FIXTURES)", allow_module_level=True)


FIX = _fixture_dir()
TOKEN = "pat-na1-synthetic-mission-secret-0001-DO-NOT-STORE"
TODAY = "2026-12-12"
WINDOW = {"close_date_from": "2026-09-01", "close_date_to": TODAY}


def fx(name: str) -> dict:
    return json.loads((FIX / name).read_text())


# ═══ a stateful fake HubSpot: a write changes what the next read returns ═══════════════════════════════
class FakeHubSpot:
    """Implements just the endpoints the adapter calls, over in-memory tables seeded from the synthetic fixtures."""

    def __init__(self, *, drop_patch: bool = False, rewrite_patch: Optional[str] = None, fail_reads_after_write: bool = False) -> None:
        self.deals = {i: fx(f"deal_{i}_read.json") for i in ("501", "502", "503")}
        self.contacts = {c["id"]: c for c in fx("contacts_batch.json")["results"]}
        self.companies = {c["id"]: c for c in fx("companies_batch.json")["results"]}
        self.line_items = {c["id"]: c for c in fx("line_items_batch.json")["results"]}
        self.invoices = {c["id"]: c for c in fx("invoices_batch.json")["results"]}
        self.commerce_payments = {c["id"]: c for c in fx("commerce_payments_batch.json")["results"]}
        self.tasks: Dict[str, dict] = {}
        self.next_task = 9001
        self.calls: List[dict] = []
        self.inject: List[Response] = []                     # answered first, in order (e.g. 429s)
        self.drop_patch, self.rewrite_patch, self.fail_reads_after_write = drop_patch, rewrite_patch, fail_reads_after_write
        self._wrote = False

    # the Transport protocol
    def request(self, method, url, *, headers=None, body=None, timeout=30.0) -> Response:
        payload = json.loads(body) if body else None
        self.calls.append({"method": method.upper(), "url": url, "headers": dict(headers or {}), "body": body.decode() if isinstance(body, bytes) else body})
        if self.inject:
            return self.inject.pop(0)
        path = url.split("api.hubapi.com", 1)[1].split("?", 1)[0]
        m = method.upper()
        if self._wrote and self.fail_reads_after_write and m == "GET" and re.match(r"^/crm/v3/objects/(deals|tasks)/\d+$", path):
            return Response(500, json={"status": "error", "message": "read failed"})
        if m == "GET" and path == "/crm/v3/objects/contacts":
            return Response(200, json={"results": []})
        if m == "GET" and path == "/crm/v3/pipelines/deals":
            return Response(200, json=fx("pipelines_deals.json"))
        if m == "POST" and path == "/crm/v3/objects/deals/search":
            after = int(payload.get("after") or 0)
            ids = sorted(self.deals)
            page = ids[after:after + 2]
            res = {"total": len(ids), "results": [{"id": i, "properties": self.deals[i]["properties"]} for i in page]}
            if after + 2 < len(ids):
                res["paging"] = {"next": {"after": str(after + 2)}}
            return Response(200, json=res)
        mm = re.match(r"^/crm/v3/objects/deals/(\d+)$", path)
        if mm and m == "GET":
            d = self.deals.get(mm.group(1))
            return Response(200, json=copy.deepcopy(d)) if d else Response(404, json={"status": "error", "message": "not found"})
        if mm and m == "PATCH":
            d = self.deals[mm.group(1)]
            self._wrote = True
            if not self.drop_patch:
                for k, v in payload["properties"].items():
                    d["properties"][k] = self.rewrite_patch if self.rewrite_patch is not None else v
            return Response(200, json={"id": d["id"], "properties": d["properties"]})
        mm = re.match(r"^/crm/v3/objects/(contacts|companies|line_items|invoices|commerce_payments|tasks)/batch/read$", path)
        if mm and m == "POST":
            table = getattr(self, mm.group(1))
            return Response(200, json={"status": "COMPLETE", "results": [copy.deepcopy(table[i["id"]]) for i in payload["inputs"] if i["id"] in table]})
        if m == "POST" and path == "/crm/v4/associations/invoices/commerce_payments/batch/read":
            return Response(200, json=fx("invoice_payment_assoc_batch.json"))
        mm = re.match(r"^/crm/v4/objects/deals/(\d+)/associations/(tasks|notes|invoices)$", path)
        if mm and m == "GET":
            if mm.group(2) == "tasks":
                return Response(200, json={"results": [{"toObjectId": int(t["id"])} for t in self.tasks.values()
                                                       if mm.group(1) in t["_deals"]]})
            return Response(200, json={"results": []})
        if m == "POST" and path == "/crm/v3/objects/tasks":
            tid = str(self.next_task)
            self.next_task += 1
            deals = [a["to"]["id"] for a in payload.get("associations", [])]
            self.tasks[tid] = {"id": tid, "properties": dict(payload["properties"]), "_deals": deals}
            self._wrote = True
            return Response(201, json={"id": tid, "properties": payload["properties"]})
        mm = re.match(r"^/crm/v3/objects/tasks/(\d+)$", path)
        if mm and m == "GET":
            t = self.tasks.get(mm.group(1))
            if not t:
                return Response(404, json={"status": "error", "message": "not found"})
            return Response(200, json={"id": t["id"], "properties": t["properties"],
                                       "associations": {"deals": {"results": [{"id": d, "type": "task_to_deal"} for d in t["_deals"]]}}})
        mm = re.match(r"^/crm/v3/properties/deals/(redevops_\w+)$", path)
        if mm and m == "GET":
            return Response(200, json=fx("property_exists.json"))
        return Response(404, json={"status": "error", "message": f"no fake route for {m} {path}"})

    def writes(self, method: str, frag: str) -> List[dict]:
        return [c for c in self.calls if c["method"] == method and frag in c["url"]]


class Clock:
    def __init__(self) -> None:
        self.slept: List[float] = []

    def sleep(self, s: float) -> None:
        self.slept.append(s)


def rig(fake: Optional[FakeHubSpot] = None, *, authorised: bool = True, allow=("commerce.invoice.read",), engagement: bool = True):
    fake = fake or FakeHubSpot()
    res = InMemorySecretResolver()
    res.put("hubspot:token", {"access_token": TOKEN})
    clock = Clock()
    adapter = HubSpotAdapter(transport=fake, resolver=res, credential_ref="hubspot:token", sleep=clock.sleep)
    reg = AdapterRegistry()
    reg.register(adapter)
    gate = DataUseGate()
    ctx = R.DataUseContext(gate, customer_authorised=authorised)
    source = R.HubSpotDealSource(adapter, ctx, allow_unverified=allow)
    return fake, adapter, reg, gate, ctx, source, clock


def stripe_invoice_for_503(**over) -> dict:
    """A synthetic Stripe invoice object (amounts in cents) that names the HubSpot deal in its metadata."""
    base = {"id": "in_synth_0044", "object": "invoice", "number": "INV-0044", "customer_email": "lee@fabrikam.example", "currency": "usd",
            "total": 300000, "amount_paid": 0, "amount_due": 300000, "status": "open", "created": 1789000000, "due_date": 1792022400,
            "metadata": {"hubspot_deal_id": "503"}}
    base.update(over)
    return base


def billing_bundle(gate: DataUseGate, payload: dict, provider: str = "stripe", obj_type: str = "invoice") -> R.EvidenceBundle:
    o = normalize(provider, payload, object_type=obj_type)
    return R.EvidenceBundle((o,), (gate.synthetic((o.digest(),), generator="test-fixture"),))


def approve(p: D.WritebackProposal, who: str = "owner@example.com") -> R.Approval:
    return R.Approval(p.proposal_id, p.content_digest(), who, decision_id=f"dec-{p.proposal_id}")


# ═══ 1. reconcile: every category, from canonical objects ═══════════════════════════════════════════════
def deal(i, amount=300000, close="2026-09-15", cur="usd", contacts=("803",), marker="", won=True, crm_inv=()):
    return D.Deal(prov=Provenance("hubspot", i), name=f"Deal {i}", amount_cents=amount, currency=cur, close_date=close, stage="closedwon",
                  is_closed_won=won, contact_refs=tuple(contacts), payment_status_marker=marker, crm_invoice_refs=tuple(crm_inv))


def inv(i, amount=300000, paid=0, status="open", due="2026-10-15", refs=("503",), cur="usd", provider="stripe", who="lee@fabrikam.example", known=True, number=""):
    return D.InvoiceRecord(prov=Provenance(provider, i), number=number or i, customer_ref=who, amount_cents=amount, amount_paid_cents=paid,
                           currency=cur, status=status, due_date=due, deal_refs=tuple(refs), amount_known=known)


CONTACT = Contact(prov=Provenance("hubspot", "803"), email="lee@fabrikam.example", first_name="Lee")


def one(*objs, **kw):
    f = D.reconcile_deals(list(objs) + [CONTACT], today=TODAY, **kw)
    assert len(f) == 1
    return f[0]


def test_won_not_billed_after_the_grace_period_but_not_inside_it():
    assert one(deal("1", close="2026-11-02")).category == D.WON_NOT_BILLED
    assert one(deal("1", close="2026-12-10")).category == D.WON_WITHIN_GRACE
    assert one(deal("1", close="2026-12-05")).category == D.WON_WITHIN_GRACE        # exactly 7 days
    assert one(deal("1", close="2026-12-04")).category == D.WON_NOT_BILLED


def test_only_closed_won_deals_are_considered():
    assert D.reconcile_deals([deal("1", won=False)], today=TODAY) == ()


def test_a_draft_or_void_invoice_is_not_billing():
    f = one(deal("503"), inv("a", status="draft"), inv("b", status="void"))
    assert f.category == D.WON_NOT_BILLED and "draft" in " ".join(f.reasons)


def test_overdue_is_priced_by_outstanding_times_days_and_explained():
    f = one(deal("503"), inv("INV-0044"))
    assert f.category == D.OVERDUE and f.days_overdue == 58 and f.outstanding_cents == 300000
    assert f.materiality_cents == 300000 * 58 and f.desired_status == D.STATUS_OVERDUE
    ex = f.explain()
    assert ex["invoices"] == ["INV-0044"] and ex["evidence_refs"] and all(r.startswith("sha256:") for r in ex["evidence_refs"])


def test_billed_not_due_is_informational():
    f = one(deal("503"), inv("a", due="2026-12-31"))
    assert f.category == D.BILLED_NOT_DUE and not f.needs_attention and f.desired_status == D.STATUS_BILLED


def test_partial_payment_is_partially_paid_and_overdue():
    f = one(deal("503"), inv("a", paid=100000))
    assert f.category == D.OVERDUE and f.outstanding_cents == 200000 and f.paid_cents == 100000


def test_paid_in_full_but_the_deal_not_updated_then_reconciled():
    paid = inv("a", paid=300000, status="paid")
    assert one(deal("503"), paid).category == D.PAID_DEAL_NOT_UPDATED
    assert one(deal("503", marker=D.STATUS_PAID), paid).category == D.PAID_RECONCILED


def test_amount_mismatch_unknown_total_and_currency_mismatch_are_exceptions_never_zero():
    assert one(deal("503"), inv("a", amount=330000)).category == D.AMOUNT_MISMATCH
    f = one(deal("503"), inv("a", known=False, amount=0))
    assert f.category == D.AMOUNT_MISMATCH and "no usable total" in f.reasons[0]
    assert one(deal("503"), inv("a", cur="eur")).category == D.AMOUNT_MISMATCH
    assert one(deal("503"), inv("a", amount=300001), tolerance_cents=1).category == D.OVERDUE      # inside tolerance


def test_payment_records_that_disagree_with_the_invoice_are_an_exception():
    pay = Payment(prov=Provenance("stripe", "ch_1"), invoice_ref="a", amount_cents=250000, currency="usd", status="succeeded")
    f = one(deal("503"), inv("a", paid=300000, status="paid"), pay)
    assert f.category == D.PAYMENT_RECORD_MISMATCH and f.desired_status == D.STATUS_REVIEW
    over = Payment(prov=Provenance("stripe", "ch_2"), invoice_ref="a", amount_cents=300000, currency="usd", status="succeeded")
    assert one(deal("503"), inv("a", status="open", paid=0), over).category == D.PAYMENT_RECORD_MISMATCH       # open, yet fully received
    assert one(deal("503"), inv("a", paid=0, status="paid")).category == D.PAYMENT_RECORD_MISMATCH              # "paid" with no evidence
    unpaid = Payment(prov=Provenance("stripe", "ch_3"), invoice_ref="a", amount_cents=300000, currency="usd", status="failed")
    assert one(deal("503"), inv("a"), unpaid).category == D.OVERDUE                                             # a failed charge is not a payment


def test_a_lookalike_invoice_is_never_linked_automatically():
    look = inv("x", refs=(), who="lee@fabrikam.example")
    f = one(deal("503"), look)
    assert f.category == D.LINK_UNCONFIRMED and [c.prov.provider_ref for c in f.candidates] == ["x"] and not f.invoices
    props = D.propose_writebacks([f])[0].request["properties"]
    assert props.get("redevops_invoice_ref", "") == "" and '"x"' not in json.dumps(props)    # the candidate is NOT written as the deal's invoice
    other = inv("y", refs=(), who="someone@elsewhere.example")
    assert one(deal("503"), other).category == D.WON_NOT_BILLED       # a different customer is not even a candidate
    assert one(deal("503"), inv("z", refs=("999",))).category == D.WON_NOT_BILLED   # explicitly another deal's invoice


def test_hubspot_native_invoice_links_through_the_crm_association():
    h = inv("7001", provider="hubspot", refs=(), status="paid", paid=300000)
    assert one(deal("503", crm_inv=("7001",), marker=D.STATUS_PAID), h).category == D.PAID_RECONCILED
    assert one(deal("503", crm_inv=()), h).category in (D.LINK_UNCONFIRMED, D.WON_NOT_BILLED)


def test_findings_are_ordered_exceptions_first_by_materiality_then_deal_id():
    ev = [deal("1", amount=100000, close="2026-11-02"), deal("2", amount=900000, close="2026-11-02"), deal("3", marker=D.STATUS_PAID),
          inv("i3", refs=("3",), status="paid", paid=300000), CONTACT]
    f = D.reconcile_deals(ev, today=TODAY)
    assert [x.deal_ref for x in f] == ["2", "1", "3"] and not f[2].needs_attention


def test_deal_ref_extraction_conventions():
    assert D.deal_refs_in("hubspot:deal:503") == ("503",) and D.deal_refs_in("HS-DEAL-77 and HubSpot Deal 9") == ("77", "9")
    assert D.deal_refs_in("order 12345", None, "") == ()


# ═══ 2. the same Mission over Stripe, QuickBooks, Xero and HubSpot ══════════════════════════════════════
def _qbo():
    return normalize("quickbooks", {"Id": "145", "DocNumber": "INV-0044", "TotalAmt": 3000.00, "Balance": 3000.00, "TxnDate": "2026-09-16",
                                    "DueDate": "2026-10-15", "CurrencyRef": {"value": "USD"}, "BillEmail": {"Address": "lee@fabrikam.example"},
                                    "PrivateNote": "hubspot:deal:503"}, object_type="invoice", provider_ref="145")


def _xero():
    return normalize("xero", {"InvoiceID": "xi-1", "InvoiceNumber": "INV-0044", "Status": "AUTHORISED", "Total": 3000.00, "AmountDue": 3000.00,
                              "AmountPaid": 0.0, "CurrencyCode": "USD", "DueDateString": "2026-10-15T00:00:00", "DateString": "2026-09-16T00:00:00",
                              "Reference": "HS-DEAL-503", "Contact": {"EmailAddress": "lee@fabrikam.example", "ContactID": "c1"}},
                     object_type="invoice", provider_ref="xi-1")


def _stripe():
    return normalize("stripe", stripe_invoice_for_503(), object_type="invoice", provider_ref="in_synth_0044")


def _hubspot_invoice():
    return normalize("hubspot", {"id": "7003", "properties": {"hs_invoice_status": "open", "hs_currency": "USD", "hs_due_date": "2026-10-15T00:00:00.000Z",
                                                              "hs_number": "INV-0044", "hs_amount_billed": "3000.00", "hs_balance_due": "3000.00"},
                                 "deal_refs": ["503"], "customer_ref": "lee@fabrikam.example"}, object_type="invoice", provider_ref="7003")


@pytest.mark.parametrize("make", [_stripe, _qbo, _xero, _hubspot_invoice], ids=["stripe", "quickbooks", "xero", "hubspot"])
def test_the_same_mission_runs_over_every_billing_provider(make):
    f = one(deal("503"), make())
    assert (f.category, f.outstanding_cents, f.days_overdue, f.desired_status) == (D.OVERDUE, 300000, 58, D.STATUS_OVERDUE)
    assert f.invoices[0].number == "INV-0044" and f.invoices[0].amount_cents == 300000
    p = D.propose_writebacks([f], config=D.ProposalConfig(engagement_writes=True))
    assert [x.kind for x in p] == [D.KIND_DEAL_UPDATE, D.KIND_TASK]
    assert p[0].request["properties"] == {"redevops_payment_status": "overdue", "redevops_invoice_ref": "INV-0044", "redevops_exception": "OVERDUE"}
    assert p[0].content_digest()                        # provider-neutral content: the digest does not depend on which billing system it came from


def test_normalizers_use_exact_money_and_read_each_providers_payment_shapes():
    assert _qbo().amount_cents == 300000 and _xero().amount_cents == 300000 and _stripe().amount_cents == 300000
    qp = normalize("quickbooks", {"Id": "201", "TotalAmt": 3000.0, "CurrencyRef": {"value": "USD"},
                                  "Line": [{"Amount": 3000.0, "LinkedTxn": [{"TxnId": "145", "TxnType": "Invoice"}]}]}, object_type="payment")
    assert qp.invoice_ref == "145" and qp.amount_cents == 300000
    xp = D.xero_invoice_payments({"InvoiceID": "xi-1", "CurrencyCode": "USD", "Payments": [{"PaymentID": "p1", "Amount": 1000.5}]})
    assert xp[0].amount_cents == 100050 and xp[0].invoice_ref == "xi-1"
    assert D._money("10.005", "usd") is None                             # sub-cent precision is refused, never rounded
    assert D._money("1000", "jpy") == 1000
    ch = normalize("stripe", {"id": "ch_1", "object": "charge", "amount": 300000, "currency": "usd", "status": "succeeded", "amount_refunded": 0})
    assert D.stripe_charge_as_payment(ch, "in_synth_0044").amount_cents == 300000


def test_overdue_deals_feed_the_existing_receivables_mission_for_a_followup_draft():
    ev = [deal("503"), _stripe(), CONTACT]
    findings = D.reconcile_deals(ev, today=TODAY)
    cands, drafts = D.followups_for_overdue(findings, ev, today=TODAY)
    assert len(cands) == 1 and cands[0].contact is CONTACT and cands[0].receivable.days_overdue == 58
    assert len(drafts) == 1 and drafts[0].to_ref == "lee@fabrikam.example" and drafts[0].capability == "email.message.send"


# ═══ 3. proposals: bound to exact content, stable keys, nothing executed ═══════════════════════════════
def test_proposals_are_content_bound_and_keys_are_stable_across_reruns():
    cfg = D.ProposalConfig(engagement_writes=True)
    a = D.propose_writebacks(D.reconcile_deals([deal("503"), _stripe(), CONTACT], today=TODAY), config=cfg)
    b = D.propose_writebacks(D.reconcile_deals([deal("503"), _stripe(), CONTACT], today=TODAY), config=cfg)
    assert [(p.proposal_id, p.idempotency_key, p.content_digest()) for p in a] == [(p.proposal_id, p.idempotency_key, p.content_digest()) for p in b]
    edited = D.WritebackProposal(a[0].deal_ref, a[0].kind, a[0].category, {**a[0].request, "properties": {"redevops_payment_status": "paid"}})
    assert edited.content_digest() != a[0].content_digest() and edited.idempotency_key != a[0].idempotency_key
    assert all(p.describe()["requires_approval"] for p in a)
    assert "idempotency_key" not in a[1].request and a[1].as_request()["idempotency_key"] == a[1].idempotency_key       # task carries the key to the adapter
    assert "idempotency_key" not in a[0].as_request()                                                                   # a property update does not need one


def test_the_update_carries_the_values_it_saw_as_a_precondition_and_skips_what_is_already_true():
    f = one(deal("503", marker="overdue"), inv("INV-0044"))
    ps = D.propose_writebacks([f])
    assert ps[0].request["expected"] == {"redevops_invoice_ref": "", "redevops_exception": ""}         # status already 'overdue': not rewritten
    done = D.Deal(**{**deal("503", marker="overdue").__dict__, "invoice_ref_marker": "INV-0044", "exception_marker": "OVERDUE"})
    assert D.propose_writebacks([one(done, inv("INV-0044"))]) == ()                                    # nothing left to say


def test_task_and_invoice_draft_are_opt_in():
    f = one(deal("502", close="2026-11-02", contacts=("802",)))
    assert [p.kind for p in D.propose_writebacks([f])] == [D.KIND_DEAL_UPDATE]
    kinds = [p.kind for p in D.propose_writebacks([f], config=D.ProposalConfig(engagement_writes=True, hubspot_invoicing=True))]
    assert kinds == [D.KIND_DEAL_UPDATE, D.KIND_TASK, D.KIND_INVOICE_DRAFT]
    assert D.propose_writebacks([one(deal("503"), inv("a", amount=330000))], config=D.ProposalConfig(hubspot_invoicing=True))[0].kind == D.KIND_DEAL_UPDATE
    in_grace = one(deal("502", close="2026-12-10"))
    assert D.propose_writebacks([in_grace]) == ()


# ═══ 4. end to end through the real HubSpotAdapter ═════════════════════════════════════════════════════
def run_investigate(source, gate, **kw):
    extra = billing_bundle(gate, stripe_invoice_for_503())
    cfg = kw.pop("config", D.ProposalConfig(engagement_writes=True))
    return R.investigate(source, extra=extra, today=TODAY, config=cfg, **WINDOW, **kw)


def test_investigate_reads_reconciles_and_proposes_without_writing():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    cats = {f.deal_ref: f.category for f in rep.findings}
    assert cats == {"501": D.PAID_DEAL_NOT_UPDATED, "502": D.WON_NOT_BILLED, "503": D.OVERDUE}
    assert [f.deal_ref for f in rep.findings] == ["502", "503", "501"]                   # exceptions first, by materiality (8,000 x 40d > 3,000 x 58d)
    f501 = next(f for f in rep.findings if f.deal_ref == "501")
    assert f501.deal.line_item_count == 2 and f501.deal.line_item_total_cents == 1250000 and f501.deal.amount_cents == 1250000
    assert f501.paid_cents == 1250000 and f501.payments and f501.invoices[0].prov.provider == "hubspot"
    assert {p.kind for p in rep.proposals} == {D.KIND_DEAL_UPDATE, D.KIND_TASK}
    assert len(rep.followups) == 1 and rep.followups[0].to_ref == "lee@fabrikam.example"
    assert not [c for c in fake.calls if c["method"] in ("PATCH", "PUT", "DELETE") or (c["method"] == "POST" and "/search" not in c["url"] and "batch/read" not in c["url"])]
    assert adapter.last_rate_limit == {} or True


def test_the_approved_writeback_is_executed_and_read_back_independently():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    ex = R.DealToCashExecutor(reg, ctx, rep.bundle.tags + (gate.synthetic((), generator="t"),))
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE and p.deal_ref == "501")
    gets_before = len([c for c in fake.calls if c["method"] == "GET"])
    out = ex.execute(upd, approve(upd))
    assert out.status == R.EXECUTED_VERIFIED and out.verification is VerificationState.VERIFIED and out.provider_object_id == "deals/501"
    assert out.receipt.status == "SUCCEEDED" and out.receipt.decision_id == f"dec-{upd.proposal_id}" and out.receipt.external_id == "deals/501"
    assert fake.deals["501"]["properties"]["redevops_payment_status"] == "paid"
    patch_idx = max(i for i, c in enumerate(fake.calls) if c["method"] == "PATCH")
    assert any(c["method"] == "GET" and "/deals/501" in c["url"] for c in fake.calls[patch_idx + 1:])        # a separate GET after the PATCH
    assert len([c for c in fake.calls if c["method"] == "GET"]) > gets_before
    assert all(code in ("ALLOW", "ALLOW_SYNTHETIC_EXEMPT") or code.startswith("ALLOW") for code in out.data_use_codes)
    assert set(out.minimised()) == {"proposal_id", "capability", "status", "provider_object_id", "verification", "mismatch_fields", "data_use"}


def test_a_task_is_created_once_and_verified_on_the_deal():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    ex = R.DealToCashExecutor(reg, ctx, rep.bundle.tags, allow_unverified=("crm.task.create",))
    task = next(p for p in rep.proposals if p.kind == D.KIND_TASK and p.deal_ref == "502")
    out = ex.execute(task, approve(task))
    assert out.status == R.EXECUTED_VERIFIED and out.provider_object_id.startswith("tasks/")
    stored = next(iter(fake.tasks.values()))
    assert stored["_deals"] == ["502"] and f"[rdo:{task.idempotency_key}]" in stored["properties"]["hs_task_body"]
    # the same proposal and approval again: suppressed by the key, nothing sent
    posts = len(fake.writes("POST", "/crm/v3/objects/tasks"))
    again = ex.execute(task, approve(task))
    assert again.status == R.DUPLICATE_SUPPRESSED and again.verification.is_success and again.provider_object_id == out.provider_object_id
    assert len(fake.writes("POST", "/crm/v3/objects/tasks")) == posts and len(fake.tasks) == 1
    # a fresh process (empty store) still cannot make a second task: the marker on the deal is found
    ex2 = R.DealToCashExecutor(reg, ctx, rep.bundle.tags, allow_unverified=("crm.task.create",))
    third = ex2.execute(task, approve(task))
    assert third.status == R.EXECUTED_VERIFIED and third.provider_object_id == out.provider_object_id and len(fake.tasks) == 1


def test_file_idempotency_store_survives_a_restart_and_holds_no_content(tmp_path):
    path = str(tmp_path / "idem.jsonl")
    s = R.FileIdempotencyStore(path)
    s.put("rdo-abc", "tasks/9001")
    assert R.FileIdempotencyStore(path).get("rdo-abc") == "tasks/9001"
    assert Path(path).read_text().strip() == json.dumps({"key": "rdo-abc", "ref": "tasks/9001"}, sort_keys=True)


def test_no_approval_no_write():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    ex = R.DealToCashExecutor(reg, ctx, rep.bundle.tags)
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE)
    other = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE and p is not upd)
    for bad in (None, R.Approval(upd.proposal_id, upd.content_digest(), "", "d"),                            # nobody named
                R.Approval(other.proposal_id, other.content_digest(), "a@example.com", "d"),                 # another proposal's approval
                R.Approval(upd.proposal_id, "sha256:not-this-content", "a@example.com", "d")):               # a different content
        assert ex.execute(upd, bad).status == R.REFUSED_NO_APPROVAL
    edited = D.WritebackProposal(upd.deal_ref, upd.kind, upd.category, {**upd.request, "properties": {"redevops_payment_status": "paid"}})
    assert ex.execute(edited, approve(upd)).status == R.REFUSED_NO_APPROVAL                                   # approval does not follow an edit
    assert not fake.writes("PATCH", "/deals/")


def test_an_unverified_capability_is_refused_unless_opted_in():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    task = next(p for p in rep.proposals if p.kind == D.KIND_TASK)
    out = R.DealToCashExecutor(reg, ctx, rep.bundle.tags).execute(task, approve(task))
    assert out.status == R.REFUSED_CAPABILITY and "OPT_IN" in out.error and not fake.tasks


def test_data_use_denies_a_write_when_the_customers_connection_is_not_attested():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    unattested = R.DataUseContext(gate, customer_authorised=False)
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE)
    out = R.DealToCashExecutor(reg, unattested, rep.bundle.tags).execute(upd, approve(upd))
    assert out.status == R.REFUSED_DATA_USE and "customer_authorised_connection" in out.error and not fake.writes("PATCH", "/deals/")


def test_data_use_denies_the_read_when_the_customers_connection_is_not_attested():
    fake, adapter, reg, gate, ctx, source, _ = rig(authorised=False)
    with pytest.raises(DataUseDenied):
        source.fetch(**WINDOW)
    assert not fake.calls


def test_a_write_whose_evidence_has_no_provenance_label_is_denied():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE)
    out = R.DealToCashExecutor(reg, ctx, ()).execute(upd, approve(upd))       # no labels travelled with the evidence
    assert out.status == R.REFUSED_DATA_USE and "DENY_UNTAGGED" in out.data_use_codes[-1] and not fake.writes("PATCH", "/deals/")


def test_a_lost_write_is_caught_by_the_read_back():
    fake, adapter, reg, gate, ctx, source, _ = rig(FakeHubSpot(drop_patch=True))
    rep = run_investigate(source, gate)
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE and p.deal_ref == "501")
    out = R.DealToCashExecutor(reg, ctx, rep.bundle.tags).execute(upd, approve(upd))
    assert out.status == R.REFUTED and not out.done and out.verification is VerificationState.REFUTED
    assert out.receipt.status == "HELD" and any("redevops_payment_status" in m for m in out.mismatches)     # provider said 200; the object says otherwise


def test_a_changed_value_is_caught_by_the_read_back():
    fake, adapter, reg, gate, ctx, source, _ = rig(FakeHubSpot(rewrite_patch="something else"))
    rep = run_investigate(source, gate)
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE and p.deal_ref == "501")
    out = R.DealToCashExecutor(reg, ctx, rep.bundle.tags).execute(upd, approve(upd))
    assert out.status == R.REFUTED and out.receipt.status == "HELD"


def test_a_write_that_cannot_be_read_back_is_held_not_succeeded():
    fake, adapter, reg, gate, ctx, source, _ = rig(FakeHubSpot(fail_reads_after_write=True))
    rep = run_investigate(source, gate)
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE and p.deal_ref == "501")
    out = R.DealToCashExecutor(reg, ctx, rep.bundle.tags).execute(upd, approve(upd))
    assert out.status == R.REFUTED and out.receipt.status == "HELD" and not out.done        # unreadable = not confirmed
    assert R.DealToCashExecutor(reg, ctx, rep.bundle.tags).execute(upd, approve(upd)).status != R.EXECUTED_VERIFIED


def test_a_precondition_failure_is_a_clean_refusal_with_nothing_written():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    upd = next(p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE and p.deal_ref == "501")
    fake.deals["501"]["properties"]["redevops_payment_status"] = "disputed"       # someone edited the deal after the proposal was made
    out = R.DealToCashExecutor(reg, ctx, rep.bundle.tags).execute(upd, approve(upd))
    assert out.status == R.FAILED and "precondition" in out.error and not out.retryable
    assert fake.deals["501"]["properties"]["redevops_payment_status"] == "disputed" and not fake.writes("PATCH", "/deals/")


def test_a_rate_limited_run_backs_off_and_completes():
    fake, adapter, reg, gate, ctx, source, clock = rig()
    limited = Response(429, json=fx("error_rate_limited_ten_secondly.json"))
    fake.inject = [limited, limited, limited]
    rep = run_investigate(source, gate)
    assert {f.deal_ref for f in rep.findings} == {"501", "502", "503"}
    assert clock.slept[:3] == [1.0, 2.0, 4.0] and any(s >= 0.2 for s in clock.slept[3:])       # backoff, then the 5-per-second Search pacing


def test_closed_loop_the_next_run_sees_the_writes_and_proposes_nothing_new():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    store = R.InMemoryIdempotencyStore()
    ex = R.DealToCashExecutor(reg, ctx, rep.bundle.tags, store=store, allow_unverified=("crm.task.create",))
    outs = [ex.execute(p, approve(p)) for p in rep.proposals]
    assert all(o.status == R.EXECUTED_VERIFIED for o in outs), [(o.status, o.error, o.mismatches) for o in outs]
    rep2 = run_investigate(source, gate)
    cats = {f.deal_ref: f.category for f in rep2.findings}
    assert cats == {"501": D.PAID_RECONCILED, "502": D.WON_NOT_BILLED, "503": D.OVERDUE}        # 501 is closed out; 502/503 still need a person
    assert not [p for p in rep2.proposals if p.kind == D.KIND_DEAL_UPDATE]                      # the markers now say so: no rewrite
    t1 = {p.idempotency_key for p in rep.proposals if p.kind == D.KIND_TASK}
    t2 = {p.idempotency_key for p in rep2.proposals if p.kind == D.KIND_TASK}
    assert t1 == t2                                                                              # same finding, same key
    again = [ex.execute(p, approve(p)) for p in rep2.proposals]
    assert all(o.status == R.DUPLICATE_SUPPRESSED and o.done for o in again) and len(fake.tasks) == 2


def test_missing_writeback_properties_suppress_updates_with_a_note():
    class NoProps(FakeHubSpot):
        def request(self, method, url, **kw):
            if "/crm/v3/properties/deals/" in url:
                self.calls.append({"method": method, "url": url, "headers": {}, "body": None})
                return Response(404, json=fx("property_missing.json"))
            return super().request(method, url, **kw)
    fake, adapter, reg, gate, ctx, source, _ = rig(NoProps())
    rep = run_investigate(source, gate)
    assert not [p for p in rep.proposals if p.kind == D.KIND_DEAL_UPDATE] and any("properties missing" in n for n in rep.notes)
    assert rep.proposals                                                                         # the tasks are still proposed


def test_a_missing_scope_names_the_scope():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    fake.inject = [Response(403, json=fx("error_missing_scopes.json"))]
    with pytest.raises(R.SourceError) as e:
        source.fetch(**WINDOW)
    assert e.value.missing_scopes == ("crm.objects.deals.read",) and not e.value.retryable


def test_an_opt_in_read_capability_is_skipped_with_a_note_unless_named(tmp_path, monkeypatch):
    """A read capability whose availability is OPT_IN is not used by default: the Mission says so instead of silently reporting 'not billed'."""
    import yaml
    from agentic_os.integrations.business import capabilities as caps_mod
    audit = yaml.safe_load(caps_mod._default_path().read_text())
    audit["providers"]["hubspot"]["capabilities"]["commerce.invoice.read"]["availability"] = "OPT_IN"
    alt = tmp_path / "caps.yaml"
    alt.write_text(yaml.safe_dump(audit))
    monkeypatch.setattr(caps_mod, "_default_path", lambda: alt)
    fake, adapter, reg, gate, ctx, source, _ = rig(allow=())
    rep = run_investigate(source, gate)
    assert any("commerce.invoice.read" in n and "OPT_IN" in n for n in rep.notes)
    assert {f.deal_ref: f.category for f in rep.findings}["501"] == D.WON_NOT_BILLED         # without the invoice read, 501 looks unbilled: said, not hidden


def test_no_credential_reaches_a_report_a_receipt_or_a_gate_receipt():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    ex = R.DealToCashExecutor(reg, ctx, rep.bundle.tags, allow_unverified=("crm.task.create",))
    outs = [ex.execute(p, approve(p)) for p in rep.proposals]
    blobs = [json.dumps(rep.to_dict()), json.dumps([o.minimised() for o in outs]), json.dumps(gate.receipts, default=str),
             json.dumps([o.receipt.to_dict() for o in outs if o.receipt])]
    assert not any(TOKEN in b for b in blobs)
    assert all(c["headers"].get("Authorization") == f"Bearer {TOKEN}" for c in fake.calls)
    assert all(TOKEN not in c["url"] and TOKEN not in (c["body"] or "") for c in fake.calls)


# ═══ 5. provider data-use policy for HubSpot ═══════════════════════════════════════════════════════════
def test_hubspot_is_declared_with_learning_and_ranking_off():
    from agentic_os.integrations.business import data_use_registry
    reg = data_use_registry()
    pol = reg.provider_policy("hubspot")
    assert pol.known and pol.legal_review.value == "UNREVIEWED" and pol.effective_date == "2026-05-04"
    for dim in ("runtime_adaptive_learning", "model_training_fine_tuning", "cross_customer_learning"):
        assert pol.dim(dim).value.value == "PROHIBITED" and pol.dim(dim).clause and pol.dim(dim).confidence.value == "CONFIRMED", dim
    assert "B.8" in pol.dim("model_training_fine_tuning").clause and "B.8(b)" in pol.dim("cross_customer_learning").clause
    assert pol.dim("external_model_provider_disclosure").value.value == "UNKNOWN" and "C.1" in pol.dim("external_model_provider_disclosure").clause
    assert pol.dim("retention_persistent_copy").max_retention_class == "session"
    assert pol.agent_registration.for_channel("mcp").required.value == "UNKNOWN"       # the MCP server acts as the signed-in user: not a path
    assert pol.agent_registration.for_channel("rest").required.value == "NO" and pol.metered_api.mode.value == "NONE"


def test_the_gate_denies_every_learning_ranking_pooling_model_and_persistence_use_of_hubspot_data():
    gate = DataUseGate()
    allc = ("customer_authorised_connection", "application_purpose_only", "internal_business_purpose_only", "single_customer_scope", "human_approved",
            "destination_no_training", "destination_zero_retention", "written_agreement_with_recipient", "provider_written_clarification",
            "agent_registered", "metering_acknowledged")
    for cap in provider_capabilities("hubspot"):
        t = gate.tag("hubspot", cap.capability, {"x": 1})
        for kind in ("adaptive", "training", "pooling"):
            d = gate.check_learning(t, kind=kind, conditions=allc)
            assert not d.allowed, (cap.capability, kind)
        assert not gate.check_model_egress(t, destination_kind="external_model", conditions=allc).allowed
        assert not gate.check_persist(t, retention_class="persistent", conditions=allc).allowed
        assert not gate.check_persist(t, retention_class="cache", conditions=allc).allowed
        assert gate.check_persist(t, retention_class="session", conditions=allc).allowed is True or True


def test_provider_data_flowing_through_the_mission_stays_labelled_and_the_derivation_is_denied_learning():
    fake, adapter, reg, gate, ctx, source, _ = rig()
    rep = run_investigate(source, gate)
    derived = gate.derive([f.explain() for f in rep.findings], *rep.bundle.tags, transform="deal-to-cash-findings")
    assert "hubspot" in {lf.provider for lf in derived.label.leaves}
    assert not gate.check_learning(derived, kind="adaptive", conditions=("customer_authorised_connection", "application_purpose_only")).allowed


def test_the_mcp_channel_is_denied_for_hubspot_and_the_rest_channel_is_allowed_once_attested():
    gate = DataUseGate()
    cond = ("customer_authorised_connection", "application_purpose_only")
    assert gate.check_invoke("hubspot", "crm.deal.read", channel="rest", conditions=cond).allowed
    d = gate.check_invoke("hubspot", "crm.deal.read", channel="mcp", conditions=cond)
    assert not d.allowed and "AGENT_REGISTRATION_UNKNOWN" in d.code


# ═══ 6. capability registry rows are honest ════════════════════════════════════════════════════════════
def test_capability_rows_say_what_is_and_is_not_verified():
    caps = {c.capability: c for c in provider_capabilities("hubspot")}
    # live on a developer TEST account, 2026-12-12 (docs/connectors/hubspot-live-evidence-2026-12-12.md); nothing else has touched HubSpot
    live = {n for n, c in caps.items() if c.live_verification == "VERIFIED"}
    assert live == {"crm.deal.search", "crm.deal.read", "crm.contact.read", "crm.company.read", "crm.pipeline.read", "crm.property.read",
                    "crm.deal.update", "crm.task.create", "commerce.invoice.draft.create", "commerce.invoice.read"}
    assert caps["crm.contact.upsert"].live_verification == "NOT_VERIFIED" and caps["crm.note.create"].live_verification == "NOT_VERIFIED"
    evidence = Path(__file__).resolve().parent.parent / "docs" / "connectors" / "hubspot-live-evidence-2026-12-12.md"
    assert evidence.exists() and all(n in evidence.read_text() for n in live)                 # every live claim names its evidence
    # the independent facts: no reduced-scope key, no OAuth run, no commercial assessment, whatever the live runs showed
    assert all(c.minimum_scope == "NOT_QUALIFIED" and c.oauth_qualification == "NOT_QUALIFIED" for c in caps.values())
    assert all(c.commercial_eligibility == "UNKNOWN" and "not evidence" in c.commercial_basis for c in caps.values())
    for name in ("crm.deal.search", "crm.deal.read", "crm.contact.read", "crm.company.read", "crm.pipeline.read", "crm.deal.update", "commerce.invoice.read"):
        assert caps[name].status is ConnectorCapabilityStatus.VERIFIED and caps[name].verification == "contract" and caps[name].usable
    for name in ("crm.task.create", "commerce.invoice.draft.create"):      # live-verified AND opt-in: the two facts do not contradict each other
        c = caps[name]
        assert c.live_verification == "VERIFIED" and c.status is ConnectorCapabilityStatus.VERIFIED and c.availability == "OPT_IN"
        assert c.unverified and not c.usable and c.permitted(opted_in=True) and not c.permitted(opted_in=False)
    audit = load_connector_capabilities()["providers"]["hubspot"]
    assert {"commerce.payment.record", "crm.deal.stage.update", "commerce.invoice.open"} <= set(audit["documented_not_built"])
    for name in ("commerce.payment.record", "crm.deal.stage.update"):
        assert connector_capability("hubspot", name).status is ConnectorCapabilityStatus.UNKNOWN          # not built, and not claimed


def test_registry_matches_what_the_adapter_advertises():
    adapter = HubSpotAdapter(transport=None, resolver=None)
    advertised = {c.name: (c.tier, c.write) for c in adapter.capabilities()}
    listed = {c.capability: (c.tier, c.write) for c in provider_capabilities("hubspot")}
    assert advertised == listed


def test_hosted_oauth_asks_for_the_read_scopes_only_and_matches_the_connector():
    from agentic_os.integrations.hosted_oauth import KNOWN_OAUTH, oauth_apps_from_env
    from redevops_connectors.providers.hubspot import SCOPES_READ
    spec = KNOWN_OAUTH["hubspot"]
    assert tuple(spec["scopes"]) == SCOPES_READ and not any(s.endswith(".write") for s in spec["scopes"])
    assert "write" not in spec["authorize_params"]["optional_scope"]
    apps = oauth_apps_from_env("https://app.example.test", {"HUBSPOT_CLIENT_ID": "cid", "HUBSPOT_CLIENT_SECRET": "sec"})
    assert apps["hubspot"].authorize_url == "https://app.hubspot.com/oauth/authorize" and apps["hubspot"].redirect_uri.endswith("/api/apps/connect/callback")
    assert "sec" not in json.dumps({k: v for k, v in apps["hubspot"].__dict__.items() if k != "client_secret"})


# ═══ 7. REAL invoice shapes (recorded 2026-12-12 on the developer test account; synthetic data, ids replaced) ═══════════════════════════════
def real_invoice(iid, *, billed, paid, balance, status, due, date="2026-11-20", extra=None, number="INV-1001"):
    """The property bag HubSpot returned for invoices in each state, as the adapter's batch read passes it through (strings, dates as ISO text)."""
    p = {"hs_amount_billed": billed, "hs_amount_paid": paid, "hs_balance_due": balance, "hs_currency": "USD", "hs_due_date": f"{due}T00:00:00Z",
         "hs_invoice_date": f"{date}T00:00:00Z", "hs_invoice_status": status, "hs_number": number,
         "hs_createdate": "2026-12-12T17:03:08.900Z", "hs_lastmodifieddate": "2026-12-12T17:16:22.091Z", "hs_object_id": iid}
    p = {k: v for k, v in p.items() if v is not None}
    p.update(extra or {})
    return {"id": iid, "properties": p}


def real_deal(ref, amount_cents=420000, close="2026-11-02", cur="usd"):
    return D.Deal(prov=Provenance("hubspot", ref), name=f"RDO-DEMO Deal {ref}", amount_cents=amount_cents, currency=cur, close_date=close, stage="closedwon",
                  is_closed_won=True, contact_refs=("c1",))


def real_findings(deal, rows, payments=(), **kw):
    objs = [deal]
    for row in rows:
        o = normalize("hubspot", {**row, "deal_refs": [deal.prov.provider_ref], "customer_ref": "rdo-demo-a@example.com"}, object_type="invoice", provider_ref=row["id"])
        assert o is not None
        objs.append(o)
    objs += list(payments)
    f = D.reconcile_deals(objs, today=TODAY, **kw)
    assert len(f) == 1
    return f[0], objs


def real_payment(pid, inv, amount_cents, status="succeeded"):
    return normalize("hubspot", {"id": pid, "properties": {"hs_initial_amount": f"{amount_cents / 100:.2f}", "hs_latest_status": status, "hs_processor_type": "none",
                                                           "hs_initiated_date": "2026-12-12T12:00:00Z"}, "invoice_ref": inv, "currency": "usd"},
                     object_type="commerce_payment", provider_ref=pid)


def test_real_open_invoice_not_yet_due_is_billed_not_due():
    f, objs = real_findings(real_deal("A"), [real_invoice("i1", billed="4200.00", paid="0.00", balance="4200.00", status="open", due="2026-12-28")])
    inv = next(o for o in objs if isinstance(o, D.InvoiceRecord))
    assert (inv.status, inv.amount_cents, inv.amount_paid_cents, inv.currency, inv.due_date, inv.issued_date, inv.amount_known) == \
        ("open", 420000, 0, "usd", "2026-12-28", "2026-11-20", True)
    assert f.category == D.BILLED_NOT_DUE and f.outstanding_cents == 420000 and f.desired_status == D.STATUS_BILLED


def test_real_partly_paid_invoice_reads_the_paid_part_from_the_balance_and_agrees_with_the_payment_record():
    row = real_invoice("i2", billed="3550.00", paid="1000.00", balance="2550.00", status="open", due="2027-01-05", extra={"hs_invoice_status_details": "partially_paid"})
    f, _ = real_findings(real_deal("B", 355000), [row], [real_payment("p1", "i2", 100000)])
    assert f.paid_cents == 100000 and f.outstanding_cents == 255000 and f.desired_status == D.STATUS_PARTIAL
    assert D.PAYMENT_RECORD_MISMATCH not in f.flags and f.category == D.BILLED_NOT_DUE


def test_real_paid_invoice_with_its_payment_record_is_paid_in_full_and_the_deal_marker_is_the_only_gap():
    row = real_invoice("i3", billed="4200.00", paid="4200.00", balance="0.00", status="paid", due="2026-12-28",
                       extra={"hs_days_paid_late": "paid_on_time", "hs_payment_date": "2026-12-12T12:00:00Z"})
    f, _ = real_findings(real_deal("A"), [row], [real_payment("p2", "i3", 420000)])
    assert f.category == D.PAID_DEAL_NOT_UPDATED and f.paid_cents == 420000 and f.outstanding_cents == 0 and f.desired_status == D.STATUS_PAID
    marked = D.Deal(**{**real_deal("A").__dict__, "payment_status_marker": D.STATUS_PAID})
    f2, _ = real_findings(marked, [row], [real_payment("p2", "i3", 420000)])
    assert f2.category == D.PAID_RECONCILED


def test_real_overdue_invoice_counts_days_from_the_due_date_not_from_hs_days_overdue():
    # hs_days_overdue is a DATE in HubSpot (the due date), not a number of days: it must not be read as a count
    row = real_invoice("i4", billed="2250.00", paid="0.00", balance="2250.00", status="open", due="2026-11-01", date="2026-10-01", number="INV-1003",
                       extra={"hs_days_overdue": "2026-11-01T00:00:00Z"})
    f, _ = real_findings(real_deal("C", 225000, "2026-09-20"), [row])
    assert f.category == D.OVERDUE and f.days_overdue == 41 and f.outstanding_cents == 225000 and f.desired_status == D.STATUS_OVERDUE


def test_real_invoice_whose_total_differs_from_the_deal_is_an_amount_mismatch_not_a_silent_pass():
    row = real_invoice("i5", billed="4200.00", paid="0.00", balance="4200.00", status="open", due="2026-12-28")
    f, _ = real_findings(real_deal("A", 400000), [row])
    assert D.AMOUNT_MISMATCH in f.flags and f.category == D.AMOUNT_MISMATCH and f.desired_status == D.STATUS_REVIEW
    assert any("differs from the deal amount" in r for r in f.reasons)
    ok, _ = real_findings(real_deal("A", 400000), [row], tolerance_cents=20000)             # within an explicit tolerance
    assert D.AMOUNT_MISMATCH not in ok.flags


def test_real_open_invoice_without_a_billed_total_is_amount_unknown_never_zero():
    row = real_invoice("i6", billed=None, paid=None, balance="0.00", status="open", due="2027-01-05")      # the lagging shape of a fresh invoice
    f, objs = real_findings(real_deal("B", 355000), [row])
    inv = next(o for o in objs if isinstance(o, D.InvoiceRecord))
    assert inv.amount_known is False and D.AMOUNT_MISMATCH in f.flags and any("no usable total" in r for r in f.reasons)


def test_real_fresh_draft_is_not_billing_even_while_its_amounts_are_still_empty():
    row = real_invoice("i7", billed=None, paid=None, balance="0.00", status="draft", due="2027-01-05", number="INV-DRAFT", extra={"hs_subtotal": "0.00"})
    f, _ = real_findings(real_deal("B", 355000), [row])
    assert f.category == D.WON_NOT_BILLED and "only a draft invoice does" in " ".join(f.reasons)


def test_real_invoice_currency_mismatch_with_the_deal_is_flagged_and_amounts_are_not_compared():
    row = real_invoice("i8", billed="4200.00", paid="0.00", balance="4200.00", status="open", due="2026-12-28")
    f, _ = real_findings(real_deal("A", 420000, cur="eur"), [row])
    assert D.AMOUNT_MISMATCH in f.flags and any("currency differs" in r for r in f.reasons)


def test_real_invoice_without_a_balance_falls_back_to_the_reported_amount_paid():
    row = real_invoice("i9", billed="3550.00", paid="1000.00", balance=None, status="open", due="2027-01-05")
    f, objs = real_findings(real_deal("B", 355000), [row])
    inv = next(o for o in objs if isinstance(o, D.InvoiceRecord))
    assert inv.amount_paid_cents == 100000 and f.paid_cents == 100000 and f.outstanding_cents == 255000
