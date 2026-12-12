"""SYNTHETIC world for the cross-provider deal-to-cash workflow (HubSpot + Stripe + an accounting backend).

Nothing here is a recording of a real system. It is the reference payout sample (``accounting_fixture.sample_scenario``) given a CRM and a
processor side: three closed-won deals (HubSpot ids 501/502/503) whose invoices are 4,200.00 / 3,550.00 / 2,250.00, fees 329.30, a 250.00 refund
of invoice B and a 180.00 dispute hold on invoice C, net payout 9,240.70, difference 759.30. Every record carries the explicit reference the
identity layer requires (``redevops:deal=<id>`` in Stripe metadata and in the accounting invoice memo).

A :class:`World` is plain data. Scenarios are small edits of the baseline (see :data:`SCENARIOS`); each edit is one line of the story the test
tells. The world derives, on demand, the ``AccountingScenario`` the parity backends seed (invoices, payments, credit notes, payout and bank
deposit), the HubSpot read payloads, and the Stripe-shaped payout provider. PASSING WORK DONE ON THIS WORLD IS NOT EVIDENCE ABOUT ANY LIVE SYSTEM.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Tuple

from .accounting_contract import decimal_str
from .accounting_fixture import AccountingScenario, InvoiceSpec, PaymentSpec
from .provider import InMemoryIntegrationProvider
from .reconciliation import TYPE_SIGN, BalanceTxn
from .testkit import PayoutFixture

PAYOUT_ID = "po_synth_0001"
CURRENCY = "usd"
TODAY = "2026-03-12"
WINDOW = {"close_date_from": "2026-01-01", "close_date_to": TODAY}
_FEES = {"A": 13890, "B": 11730, "C": 7310}
_ISSUED = {"A": ("2026-03-01", "2026-03-11"), "B": ("2026-03-02", "2026-03-12"), "C": ("2026-03-03", "2026-03-13")}
_RECEIVED = {"A": "2026-03-04", "B": "2026-03-05", "C": "2026-03-06"}


def _major(minor: int, cur: str = CURRENCY) -> str:
    return decimal_str(minor, cur)


@dataclass
class World:
    name: str = "baseline"
    today: str = TODAY
    payout_id: str = PAYOUT_ID
    deals: List[dict] = field(default_factory=list)          # HubSpot read payloads (normalised shape: associations are id lists)
    contacts: List[dict] = field(default_factory=list)
    customers: List[dict] = field(default_factory=list)      # Stripe customers {id, metadata}
    charges: List[dict] = field(default_factory=list)        # {key, id, amount, fee, currency, customer, metadata, created}
    refunds: List[dict] = field(default_factory=list)        # {key, id, charge, amount, created}
    disputes: List[dict] = field(default_factory=list)       # {key, id, charge, amount, status}
    invoices: List[dict] = field(default_factory=list)       # accounting {ref, customer, amount, memo}
    payments: List[dict] = field(default_factory=list)       # accounting {id, invoice_ref, amount}
    credit_notes: List[dict] = field(default_factory=list)   # accounting {ref, invoice_ref, amount}
    deposit_delta: int = 0                                   # bank deposit minus payout net (a break)

    def copy(self, name: str = "") -> "World":
        w = copy.deepcopy(self)
        if name:
            w.name = name
        return w

    # ── derived: the payout, as the processor reports it ────────────────────────────────────────────────
    def payout_txns(self) -> Tuple[List[BalanceTxn], Dict[str, str]]:
        """(balance transactions with NO invoice link, txn id -> Stripe source id). The invoice link is the identity layer's job."""
        po, txns, src = self.payout_id, [], {}
        for c in self.charges:
            t = BalanceTxn(f"txn_{po}_ch_{c['key']}", "charge", c["amount"], c["currency"], f"charge {c['id']}")
            f = BalanceTxn(f"txn_{po}_fee_{c['key']}", "fee", c["fee"], c["currency"], f"processing fee for {c['id']}")
            txns += [t, f]
            src[t.id], src[f.id] = c["id"], c["id"]
        for r in self.refunds:
            t = BalanceTxn(f"txn_{po}_re_{r['key']}", "refund", r["amount"], CURRENCY, f"refund {r['id']}")
            txns.append(t)
            src[t.id] = r["id"]
        for d in self.disputes:
            t = BalanceTxn(f"txn_{po}_dp_{d['key']}", "dispute", d["amount"], CURRENCY, f"dispute hold {d['id']}")
            txns.append(t)
            src[t.id] = d["id"]
        return txns, src

    def payout_fixture(self) -> PayoutFixture:
        txns, _ = self.payout_txns()
        net = sum(TYPE_SIGN[t.type] * t.amount for t in txns)
        return PayoutFixture(self.payout_id, CURRENCY, net_amount=net, bank_deposit=net + self.deposit_delta, txns=txns)

    # ── derived: what the accounting backend is seeded with ─────────────────────────────────────────────
    def accounting_scenario(self) -> AccountingScenario:
        invs = [InvoiceSpec(i["ref"], i["customer"], i["amount"], i.get("issued", "2026-03-01"), i.get("due", "2026-03-11")) for i in self.invoices]
        pays = [PaymentSpec(p["id"], p["invoice_ref"], p["amount"], p.get("received", "2026-03-04")) for p in self.payments]
        cns = [{"ref": c["ref"], "invoice_ref": c["invoice_ref"], "amount": c["amount"], "issued": "2026-03-08"} for c in self.credit_notes]
        dis = [{"id": d["id"], "invoice_ref": "", "amount": d["amount"], "status": d["status"]} for d in self.disputes]
        return AccountingScenario(name=self.name, payout=self.payout_fixture(), invoices=invs, payments=pays, disputes=dis, credit_notes=cns,
                                  payout_date="2026-03-10")

    def register(self) -> List[Tuple[str, str]]:
        """(DocNumber, memo text) of every accounting invoice: the memo is where ``redevops:deal=<id>;`` lives. The accounting-contract invoice
        read has no memo field, so a backend that cannot list memos reports ``register_available=False`` instead (see xprov_slots)."""
        return [(i["ref"], i.get("memo", "")) for i in self.invoices]

    # ── derived: the Stripe-shaped payout provider (engine input), with the identity layer's invoice links ─
    def stripe_payout_provider(self, invoice_refs: Mapping[str, str]) -> InMemoryIntegrationProvider:
        txns, src = self.payout_txns()
        fx = self.payout_fixture()
        p = InMemoryIntegrationProvider("stripe", capabilities=("billing.payout.read", "billing.balance_transaction.list", "object.read"))
        p.create_object("payout", {"id": fx.payout_id, "amount": fx.net_amount, "currency": fx.currency, "status": "paid", "automatic": True,
                                   "balance_transactions": [t.id for t in txns]})
        for t in txns:
            ref = invoice_refs.get(src[t.id], "") if t.type in ("refund", "dispute") else ""
            p.create_object("balance_transaction", {"id": t.id, "type": t.type, "amount": t.amount, "currency": t.currency, "payout": fx.payout_id,
                                                    "description": t.description, "source": src[t.id], **({"invoice_ref": ref} if ref else {})})
        return p

    # ── editing helpers (scenarios) ─────────────────────────────────────────────────────────────────────
    def deal(self, deal_id: str) -> dict:
        return next(d for d in self.deals if d["id"] == deal_id)

    def charge(self, key: str) -> dict:
        return next(c for c in self.charges if c["key"] == key)

    def invoice(self, ref: str) -> dict:
        return next(i for i in self.invoices if i["ref"] == ref)

    def restrict_to(self, *keys: str) -> "World":
        """Keep only the deals (and everything that belongs to them) named by key letter, e.g. ``restrict_to("A")``."""
        keep = set(keys)
        ids = {d["id"] for d in self.deals if d["key"] in keep}
        self.deals = [d for d in self.deals if d["id"] in ids]
        self.contacts = [c for c in self.contacts if c["key"] in keep]
        self.customers = [c for c in self.customers if c["key"] in keep]
        self.charges = [c for c in self.charges if c["key"] in keep or c["key"][0] in keep]
        cids = {c["id"] for c in self.charges}
        self.refunds = [r for r in self.refunds if r["charge"] in cids]
        self.disputes = [d for d in self.disputes if d["charge"] in cids]
        self.invoices = [i for i in self.invoices if i["key"] in keep]
        refs = {i["ref"] for i in self.invoices}
        self.payments = [p for p in self.payments if p["invoice_ref"] in refs]
        self.credit_notes = [c for c in self.credit_notes if c["invoice_ref"] in refs]
        return self

    def add_charge(self, key: str, deal_id: str, amount: int, *, customer: str = "", metadata: Optional[dict] = None, created: str = "2026-03-04") -> dict:
        c = {"key": key, "id": f"ch_synth_{key}", "amount": amount, "fee": round(amount * 0.029) + 30, "currency": CURRENCY, "customer": customer,
             "metadata": {"redevops:deal": deal_id} if metadata is None else metadata, "created": created}
        self.charges.append(c)
        return c

    def add_invoice(self, ref: str, key: str, amount: int, *, memo: str = "", paid: int = 0) -> dict:
        i = {"ref": ref, "key": key, "customer": f"Synthetic Customer {key}", "amount": amount, "memo": memo,
             "issued": _ISSUED.get(key[0], _ISSUED["A"])[0], "due": _ISSUED.get(key[0], _ISSUED["A"])[1]}
        self.invoices.append(i)
        if paid:
            self.payments.append({"id": f"pay_{ref}", "invoice_ref": ref, "amount": paid, "received": "2026-03-05"})
        return i

    def drop(self, *, charge: str = "", invoice: str = "", deal: str = "") -> "World":
        if charge:
            gone = self.charge(charge)
            self.charges = [c for c in self.charges if c["key"] != charge]
            self.refunds = [r for r in self.refunds if r["charge"] != gone["id"]]
            self.disputes = [d for d in self.disputes if d["charge"] != gone["id"]]
        if invoice:
            self.invoices = [i for i in self.invoices if i["ref"] != invoice]
            self.payments = [p for p in self.payments if p["invoice_ref"] != invoice]
            self.credit_notes = [c for c in self.credit_notes if c["invoice_ref"] != invoice]
        if deal:
            self.deals = [d for d in self.deals if d["id"] != deal]
        return self


# ── the baseline ─────────────────────────────────────────────────────────────────────────────────────────
_DEALS = (("A", "501", 420000, (("L501-1", 420000),)),
          ("B", "502", 355000, (("L502-1", 300000), ("L502-2", 55000))),
          ("C", "503", 225000, (("L503-1", 225000),)))


def hubspot_deal_payload(key: str, deal_id: str, amount: int, lines: Tuple[Tuple[str, int], ...], *, currency: str = "USD",
                         close: str = "2026-02-20", company: str = "", contact: str = "") -> dict:
    return {"id": deal_id, "key": key,
            "properties": {"dealname": f"RDO-DEMO Deal {key} (synthetic)", "amount": _major(amount), "closedate": f"{close}T00:00:00.000Z",
                           "dealstage": "closedwon", "pipeline": "default", "hs_is_closed_won": "true", "deal_currency_code": currency,
                           "hubspot_owner_id": "31"},
            "associations": {"contacts": [contact or f"80{deal_id[-1]}"], "companies": [company or f"900{deal_id[-1]}"], "invoices": []},
            "line_items": [{"id": lid, "properties": {"name": f"line {lid}", "amount": _major(a)}} for lid, a in lines]}


def baseline() -> World:
    w = World("baseline")
    for key, did, amount, lines in _DEALS:
        w.deals.append(hubspot_deal_payload(key, did, amount, lines, close=f"2026-02-{19 + ord(key) - 64}"))
        w.contacts.append({"key": key, "id": f"80{did[-1]}", "properties": {"email": f"ap@customer-{key.lower()}.example", "firstname": "AP", "lastname": key}})
        w.customers.append({"key": key, "id": f"cus_synth_{key}", "metadata": {"redevops:company": f"900{did[-1]}"}})
        w.charges.append({"key": key, "id": f"ch_synth_{key}", "amount": amount, "fee": _FEES[key], "currency": CURRENCY, "customer": f"cus_synth_{key}",
                          "metadata": {"redevops:deal": did}, "created": _RECEIVED[key]})
        w.invoices.append({"ref": f"SYN-INV-{key}", "key": key, "customer": f"Synthetic Customer {key}", "amount": amount, "memo": f"redevops:deal={did};",
                           "issued": _ISSUED[key][0], "due": _ISSUED[key][1]})
        w.payments.append({"id": f"pay_synth_{key}", "invoice_ref": f"SYN-INV-{key}", "amount": amount, "received": _RECEIVED[key]})
    w.refunds.append({"key": "B", "id": "re_synth_B", "charge": "ch_synth_B", "amount": 25000, "created": "2026-03-08"})
    w.disputes.append({"key": "C", "id": "dp_synth_C", "charge": "ch_synth_C", "amount": 18000, "status": "needs_response"})
    w.credit_notes.append({"ref": "SYN-CN-B", "invoice_ref": "SYN-INV-B", "amount": 25000})
    return w


# ── scenarios: each is one small edit of the baseline ────────────────────────────────────────────────────
def _clean_paid_deal() -> World:
    return baseline().restrict_to("A")


def _partially_paid() -> World:
    w = baseline().restrict_to("A")
    c = w.charge("A")
    c["amount"], c["fee"] = 200000, 5830
    w.payments[0]["amount"] = 200000
    return w


def _overpayment() -> World:
    w = baseline().restrict_to("A")
    c = w.charge("A")
    c["amount"], c["fee"] = 450000, 13080
    w.payments[0]["amount"] = 450000
    return w


def _duplicate_accounting_invoice() -> World:
    w = baseline().restrict_to("A")
    w.add_invoice("SYN-INV-A2", "A", 420000, memo="redevops:deal=501;")
    return w


def _duplicate_stripe_charge() -> World:
    w = baseline().restrict_to("A")
    w.add_charge("A2", "501", 420000, customer="cus_synth_A", created="2026-03-05")
    w.payments.append({"id": "pay_synth_A2", "invoice_ref": "SYN-INV-A", "amount": 420000, "received": "2026-03-05"})
    return w


def _mismatched_amounts() -> World:
    """The four numbers disagree: deal 4,300.00, line items 4,200.00, invoice 4,250.00, charge and payment 4,200.00."""
    w = baseline().restrict_to("A")
    w.deal("501")["properties"]["amount"] = _major(430000)
    w.invoice("SYN-INV-A")["amount"] = 425000
    return w


def _currency_mismatch() -> World:
    w = baseline().restrict_to("A")
    w.deal("501")["properties"]["deal_currency_code"] = "EUR"
    return w


def _missing_stripe_charge() -> World:
    w = baseline().drop(charge="A")          # invoice A is paid in the books with no processor evidence; the payout no longer holds it
    return w


def _missing_accounting_invoice() -> World:
    return baseline().restrict_to("A").drop(invoice="SYN-INV-A")


def _missing_hubspot_deal() -> World:
    return baseline().restrict_to("A").drop(deal="501")


def _unlinked_charge() -> World:
    w = baseline().restrict_to("A")
    w.charge("A")["metadata"] = {}           # same amount, currency and date as deal 501: a look-alike, never a link
    return w


def _link_conflict() -> World:
    w = baseline().restrict_to("A", "B")
    w.charge("A")["metadata"] = {"redevops:deal": "501", "redevops:invoice": "SYN-INV-B"}   # says invoice B; invoice B says deal 502
    return w


def _ambiguous_ref() -> World:
    w = baseline().restrict_to("A", "B")
    w.charge("A")["metadata"] = {"redevops:deal": "501|502"}
    return w


def _customer_conflict() -> World:
    w = baseline().restrict_to("A")
    w.customers[0]["metadata"] = {"redevops:company": "9999"}
    return w


def _per_line_billing() -> World:
    """Deal 502 billed per line item, each line paid by its own charge: clean."""
    w = baseline().restrict_to("B")
    w.invoices, w.payments, w.credit_notes, w.refunds, w.charges = [], [], [], [], []
    for k, (lid, amt) in zip(("B1", "B2"), (("L502-1", 300000), ("L502-2", 55000))):
        w.add_invoice(f"SYN-INV-{k}", "B", amt, memo=f"redevops:deal=502;redevops:line={lid};", paid=amt)
        w.add_charge(k, "502", amt, customer="cus_synth_B", metadata={"redevops:deal": "502", "redevops:line": lid})
    return w


def _per_line_duplicate() -> World:
    w = _per_line_billing()
    w.add_invoice("SYN-INV-B1b", "B", 300000, memo="redevops:deal=502;redevops:line=L502-1;")
    return w


def _payout_short_deposit() -> World:
    w = baseline()
    w.deposit_delta = -137
    return w


SCENARIOS = {
    "baseline": baseline,                                   # refund + dispute reduce the net: the reference 9,240.70
    "clean_paid_deal": _clean_paid_deal,
    "partially_paid": _partially_paid,
    "overpayment": _overpayment,
    "duplicate_accounting_invoice": _duplicate_accounting_invoice,
    "duplicate_stripe_charge": _duplicate_stripe_charge,
    "mismatched_amounts": _mismatched_amounts,
    "currency_mismatch": _currency_mismatch,
    "missing_stripe_charge": _missing_stripe_charge,
    "missing_accounting_invoice": _missing_accounting_invoice,
    "missing_hubspot_deal": _missing_hubspot_deal,
    "unlinked_charge": _unlinked_charge,
    "link_conflict": _link_conflict,
    "ambiguous_ref": _ambiguous_ref,
    "customer_conflict": _customer_conflict,
    "per_line_billing": _per_line_billing,
    "per_line_duplicate": _per_line_duplicate,
    "payout_short_deposit": _payout_short_deposit,
}


def scenario(name: str) -> World:
    try:
        w = SCENARIOS[name]()
    except KeyError:
        raise ValueError(f"unknown scenario {name!r}; known: {sorted(SCENARIOS)}") from None
    w.name = name
    return w
