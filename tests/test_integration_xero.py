"""Xero provider: FIXTURE-VERIFIED against synthetic fixtures and a stateful fake of Xero's documented protocol.

Nothing here ran against a live Xero organisation or the Demo Company. What is proved: the contract (reads, approval-gated
idempotent writes, independent read-back, rotation, rate-limit handling, no credential leak), and the central design decision --
Xero's Accounting API cannot reconcile a bank statement line, so the provider posts RECONCILIATION-READY entries, never sends
``IsReconciled``, and reports the human's confirmation by READING it back. Live behaviour (negative bank-transaction lines, where
filters on Reference, Idempotency-Key replay) is listed in docs/XERO_INTEGRATION.md as to-be-verified.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from agentic_os.integration import ObligationStatus
from agentic_os.integration.accounting_fixture import broken_scenario, sample_scenario
from agentic_os.integration.experiments import xero_reconciliation_ready as xr
from agentic_os.integration.provider import IntegrationError, IntegrationErrorCode
from agentic_os.integration.providers import xero as xp
from agentic_os.integration.providers import xero_core as xc
from agentic_os.integration.providers.xero_fake import BANK_ACCT_ID, FakeXero, as_request, parity_accounts
from agentic_os.integration.testkit import seed_providers
from agentic_os.integrations.business import ConnectorCapabilityStatus, connector_capability
from agentic_os.integrations.business.data_use import Tri
from agentic_os.integrations.business.data_use_gate import DataUseGate
from agentic_os.integrations.business.data_use_registry import default_registry

FIX = Path(__file__).parent / "fixtures" / "xero"
ACC = parity_accounts()
SECRETS = ("FIXTURE-CLIENT-SECRET", "FIXTURE-REFRESH-TOKEN-0", "FIXTURE-REFRESH-TOKEN-1", "FIXTURE-REFRESH-TOKEN-2",
           "FIXTURE-ACCESS-TOKEN-1", "FIXTURE-ACCESS-TOKEN-2")
COMPONENTS = [
    {"id": "txn_FX0001", "type": "charge", "amount": 12000, "invoice_ref": "1001"},
    {"id": "txn_FX0002", "type": "charge", "amount": 8000, "invoice_ref": "1002"},
    {"id": "txn_FX0003", "type": "charge", "amount": 18000, "invoice_ref": "1003"},
    {"id": "txn_FX0001:fee", "type": "fee", "amount": 378, "invoice_ref": ""},
    {"id": "txn_FX0002:fee", "type": "fee", "amount": 262, "invoice_ref": ""},
    {"id": "txn_FX0003:fee", "type": "fee", "amount": 552, "invoice_ref": ""},
    {"id": "txn_FX0004", "type": "refund", "amount": 2500, "invoice_ref": "1001"},
    {"id": "txn_FX0005", "type": "dispute", "amount": 18000, "invoice_ref": "1003"},
    {"id": "txn_FX0005:fee", "type": "fee", "amount": 1500, "invoice_ref": ""}]
REQ = {"payout": "po_FX0001", "amount": 14808, "currency": "usd", "components": COMPONENTS,
       "lines": {"charge": 38000, "fee": 2692, "refund": 2500, "dispute": 18000}}
INV_ID = "e2222222-2222-4222-8222-222222222222"
CONTACT = "c3333333-3333-4333-8333-333333333333"


def load(name):
    return json.loads((FIX / name).read_text(), parse_float=Decimal)


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


def make(fake=None, *, approve=True, accounts=ACC, refresh="FIXTURE-REFRESH-TOKEN-0", store=None, deposit_source=None):
    fake = fake or FakeXero()
    store = store or xc.MemoryTokenStore({"refresh_token": refresh, "tenant_id": fake.tenant})
    sleeps: list = []
    clock = Clock()
    env = {"XERO_TENANT_ID": fake.tenant, "XERO_CLIENT_ID": fake.client_id, "XERO_CLIENT_SECRET": fake.client_secret}
    prov = xp.XeroIntegrationProvider.from_env(
        accounts=accounts, approval=(lambda a, f: True) if approve else xp.deny_all, store=store, request=as_request(fake), env=env,
        sleep=sleeps.append, clock=clock, deposit_source=deposit_source, today=lambda: "2026-03-12")
    prov.sleeps, prov.clock = sleeps, clock
    return prov, fake, store


def seed_invoice(fake, *, status="AUTHORISED", total="120.00", due=None, number="INV-0001", iid=INV_ID):
    due = total if due is None else due
    fake.data["Invoices"][iid] = {
        "InvoiceID": iid, "InvoiceNumber": number, "Type": "ACCREC", "Status": status, "Contact": {"ContactID": CONTACT, "Name": "Synthetic Customer"},
        "CurrencyCode": "USD", "Total": Decimal(total), "AmountDue": Decimal(due), "AmountPaid": Decimal(total) - Decimal(due),
        "AmountCredited": Decimal("0.00"), "DateString": "2026-03-01T00:00:00", "Date": "/Date(1772323200000+0000)/",
        "UpdatedDateUTC": "/Date(1772323200000+0000)/"}


# ── honest surface ──────────────────────────────────────────────────────────────────────────────────────
def test_there_is_no_reconcile_write_path_and_the_registry_says_why():
    prov, fake, _ = make()
    assert [n for n in dir(prov) if "reconcil" in n.lower() and "status" not in n.lower()] == []
    assert set(xp.WRITE_CAPS) == {"accounting.bank_transaction.create", "accounting.payment.create", "accounting.manual_journal.create",
                                  "accounting.credit_note.create"}
    r = prov.execute_action("accounting.bank_reconciliation.execute", {})
    assert not r.ok and r.error is IntegrationErrorCode.VALIDATION_FAILED and fake.puts == []
    assert not prov.update_object("bank_transaction", "x", {"IsReconciled": True}).ok
    cap = lambda n: connector_capability("xero", n)  # noqa: E731
    assert cap("accounting.bank_reconciliation.execute").status is ConnectorCapabilityStatus.UNSUPPORTED
    assert cap("accounting.statement_line.read").status is ConnectorCapabilityStatus.UNSUPPORTED
    assert cap("accounting.deposit.read").status is ConnectorCapabilityStatus.UNSUPPORTED
    assert cap("accounting.bank_reconciliation.ui_automation").status is ConnectorCapabilityStatus.POLICY_BLOCKED
    for n in xp.WRITE_CAPS:
        c = cap(n)
        assert c.status is ConnectorCapabilityStatus.VERIFIED and c.write and c.tier == 3 and c.human_required and c.verification == "contract"
    for n in xp.READ_CAPS:
        assert cap(n).status is ConnectorCapabilityStatus.VERIFIED and not cap(n).write
    assert cap("accounting.nonsense").status is ConnectorCapabilityStatus.UNKNOWN


def test_every_registry_capability_is_implemented_by_the_provider_and_nothing_else_is_claimed():
    from agentic_os.integrations.business import provider_capabilities
    listed = {c.capability for c in provider_capabilities("xero")}
    # integration/all-2026-12-12: the provider also exposes the vendor-neutral accounting-contract ids (read-only), which the data-use registry must
    # know or every gate denies them (tests/test_reconciliation_provider_policy.py); they are the provider's own describe_capabilities, not extras
    contract_ids = set(xp.XeroIntegrationProvider.describe_capabilities(object.__new__(xp.XeroIntegrationProvider))) - {"object.read", "object.create"}
    assert contract_ids == {"accounting.ledger.read", "billing.invoice.read", "billing.payment.read"}
    assert listed == set(xp.READ_CAPS) | set(xp.WRITE_CAPS) | contract_ids


# ── the payout entry ────────────────────────────────────────────────────────────────────────────────────
def test_payout_entry_is_one_balanced_reconciliation_ready_receive_transaction_exact_decimals_idempotency_key():
    prov, fake, _ = make()
    r = prov.create_object("journal_entry", dict(REQ), idempotency_key="po_FX0001")
    assert r.ok and r.fields["created"] is True and r.fields["amount"] == 14808 and r.fields["balanced"] is True
    (coll, body), = fake.puts
    assert coll == "BankTransactions" and body["Type"] == "RECEIVE" and body["Status"] == "AUTHORISED"
    assert body["Reference"] == "redevops:payout=po_FX0001;" and body["BankAccount"] == {"AccountID": BANK_ACCT_ID}
    lines = sorted((l["AccountCode"], Decimal(str(l["UnitAmount"]))) for l in body["LineItems"])
    assert lines == sorted([("610", Decimal("380.00")), ("404", Decimal("-3.78")), ("404", Decimal("-2.62")), ("404", Decimal("-5.52")),
                            ("404", Decimal("-15.00")), ("611", Decimal("-25.00")), ("612", Decimal("-180.00"))])
    assert sum(u for _, u in lines) == Decimal("148.08")                       # the bank line = what the bank feed will show
    assert "IsReconciled" not in json.dumps(body, default=str)
    dispute = [l for l in body["LineItems"] if l["AccountCode"] == "612"][0]
    assert "[inv=1003 src=txn_FX0005]" in dispute["Description"]                # the open item names its invoice
    assert r.fields["open_items"][0]["amount"] == 18000                         # an ASSET held open, never a write-off
    put = [c for c in fake.calls if c[0] == "PUT"][0]
    hdr, raw = put[2], put[3]
    assert hdr["Idempotency-Key"].startswith("rd-bt-") and hdr["xero-tenant-id"] == fake.tenant and hdr["Authorization"].startswith("Bearer ")
    assert b'"UnitAmount":-3.78' in raw and b'"UnitAmount":380.00' in raw       # decimals never pass through a float
    assert r.fields["reconciliation"] == {**r.fields["reconciliation"], "state": xc.AWAITING, "human_action_required": True,
                                          "written_by_connector": False}
    assert r.fields["is_reconciled"] is False


def test_writes_need_an_approval_that_covers_exactly_this_content_and_default_denies():
    prov, fake, _ = make(approve=False)
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", dict(REQ))
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED and fake.puts == []
    fp = xc.plan_from_fields(REQ, home_currency="usd").fingerprint(ACC)
    ok, fake2, _ = make(); ok._approval = xp.approve_fingerprints(fp)
    assert ok.create_object("journal_entry", dict(REQ)).ok
    other, fake3, _ = make(); other._approval = xp.approve_fingerprints(fp)
    with pytest.raises(IntegrationError):                                    # a different amount is a different fingerprint
        other.create_object("journal_entry", {**REQ, "amount": 14808, "components": COMPONENTS[:-1] + [{**COMPONENTS[-1], "amount": 1499}]})
    assert fake3.puts == []
    # the approval covers the accounts too: another mapping needs its own approval
    plan = xc.plan_from_fields(REQ, home_currency="usd")
    assert plan.fingerprint(ACC) != plan.fingerprint(xc.Accounts(bank=BANK_ACCT_ID, clearing="610", fees="404", refunds="611", dispute_hold="612"))


def test_rerun_does_not_duplicate_and_conflicting_content_or_a_deleted_twin_is_never_overwritten():
    prov, fake, _ = make()
    a = prov.create_object("journal_entry", dict(REQ))
    b = prov.create_object("journal_entry", dict(REQ))
    assert a.external_id == b.external_id and b.fields["created"] is False and len(fake.puts) == 1
    stored = next(iter(fake.data["BankTransactions"].values()))
    stored["LineItems"][0]["LineAmount"] = Decimal("380.01")                 # somebody edited it in Xero
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", dict(REQ))
    assert e.value.code is IntegrationErrorCode.CONFLICT and len(fake.puts) == 1
    stored["Status"] = "DELETED"
    with pytest.raises(IntegrationError) as e2:
        prov.create_object("journal_entry", dict(REQ))
    assert e2.value.code is IntegrationErrorCode.CONFLICT and len(fake.puts) == 1


def test_silent_drop_is_caught_by_read_back_and_an_unknown_outcome_is_resolved():
    prov, fake, _ = make()
    fake.drop_writes = True
    with pytest.raises(IntegrationError, match="cannot be read back"):
        prov.create_object("journal_entry", dict(REQ))
    prov2, fake2, _ = make()
    prov2._c._retries = 0
    fake2.timeout_after_commit = 1
    r = prov2.create_object("journal_entry", dict(REQ))
    assert r.ok and len(fake2.data["BankTransactions"]) == 1 and len(fake2.puts) == 1
    # with retries on, the retry replays the SAME Idempotency-Key and Xero returns the original answer: still one entry
    prov3, fake3, _ = make()
    fake3.timeout_after_commit = 1
    assert prov3.create_object("journal_entry", dict(REQ)).ok and len(fake3.data["BankTransactions"]) == 1


def test_invalid_figures_and_other_currency_are_refused_before_posting():
    prov, fake, _ = make()
    no_inv_refund = [({**c, "invoice_ref": ""} if c["type"] == "refund" else c) for c in COMPONENTS]
    for mut in ({"amount": 14807}, {"currency": "eur"}, {"components": COMPONENTS + [{"id": "x", "type": "mystery", "amount": 1}]},
                {"components": no_inv_refund}, {"payout": "bad id!"}):
        with pytest.raises(IntegrationError) as e:
            prov.create_object("journal_entry", {**REQ, **mut})
        assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED
    assert fake.puts == []
    zero = {"payout": "po_ZERO1", "amount": 0, "currency": "usd", "components": [{"id": "a", "type": "charge", "amount": 100, "invoice_ref": ""},
                                                                                  {"id": "a:fee", "type": "fee", "amount": 100, "invoice_ref": ""}]}
    with pytest.raises(IntegrationError, match="net must be positive"):
        prov.create_object("journal_entry", zero)
    adj = {"amount": 14708, "components": COMPONENTS + [{"id": "a1", "type": "adjustment", "amount": -100, "invoice_ref": ""}]}
    no_susp, f4, _ = make(accounts=xc.Accounts(bank=BANK_ACCT_ID, clearing="610", fees="404", refunds="611", dispute_hold="612"))
    with pytest.raises(IntegrationError):
        no_susp.create_object("journal_entry", {**REQ, **adj})
    assert f4.puts == []
    assert prov.create_object("journal_entry", {**REQ, **adj}).ok                 # the suspense account exists


@pytest.mark.parametrize("bad", [dict(refunds="800"), dict(refunds="999"), dict(fees="200"), dict(clearing="091"), dict(clearing="404x")])
def test_account_mapping_is_validated_against_the_live_chart_before_anything_is_posted(bad):
    kw = dict(bank=BANK_ACCT_ID, clearing="610", fees="404", refunds="611", dispute_hold="612", adjustment="613")
    kw.update(bad)
    try:
        acc = xc.Accounts(**kw)
    except IntegrationError:
        return
    except xc.XeroError:
        return
    prov, fake, _ = make(accounts=acc)
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", dict(REQ))
    assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED and "account mapping refused" in e.value.detail and fake.puts == []


def test_a_non_bank_account_cannot_be_the_bank():
    acc = xc.Accounts(bank="611", clearing="610", fees="404", refunds="612", dispute_hold="613")
    prov, fake, _ = make(accounts=acc)
    with pytest.raises(IntegrationError, match="bank account is not an ACTIVE BANK"):
        prov.create_object("journal_entry", dict(REQ))
    assert fake.puts == []


# ── IsReconciled is never sent ──────────────────────────────────────────────────────────────────────────
def test_is_reconciled_is_refused_on_every_outbound_body_even_though_xero_would_honour_it():
    # control: the fake (like Xero's spec for conversion apps) honours the flag, so the guard is what protects the control
    fake = FakeXero()
    st, _h, resp = fake._put("BankTransactions", "k-ctl", json.dumps({"BankTransactions": [{
        "Type": "RECEIVE", "BankAccount": {"Code": "090"}, "IsReconciled": True,
        "LineItems": [{"Description": "x", "UnitAmount": 5, "Quantity": 1, "AccountCode": "610"}]}]}).encode())
    assert st == 200 and resp["BankTransactions"][0]["IsReconciled"] is True
    prov, fake2, _ = make()
    for body in ({"IsReconciled": True}, {"LineItems": [{"IsReconciled": False}]}, {"x": [{"y": {"isreconciled": True}}]}):
        with pytest.raises(xc.XeroError, match="never marks anything reconciled"):
            prov._c.put("bank_transaction", body, idempotency_key="k-1")
    assert fake2.puts == []
    # and none of the four builders ever emits it
    assert "IsReconciled" not in json.dumps(xc.build_receive_transaction(xc.plan_from_fields(REQ, home_currency="usd"), ACC), default=str)


# ── the human-confirmation step ─────────────────────────────────────────────────────────────────────────
def test_human_confirmation_is_a_read_and_a_say_so_never_moves_state_past_awaiting():
    prov, fake, _ = make()
    r = prov.create_object("journal_entry", dict(REQ))
    puts_before = len(fake.puts)
    s = prov.reconciliation_status(r.external_id, confirmed_by="a.accountant", note="matched in Xero")
    assert s["state"] == xc.AWAITING and s["attestation_unverified"] is True and s["written_by_connector"] is False
    fake.human_reconcile("BankTransactions", r.external_id)                   # the person presses OK on Xero's reconcile screen
    s2 = prov.reconciliation_status(r.external_id, confirmed_by="a.accountant")
    assert s2["state"] == xc.RECONCILED and s2["is_reconciled_in_xero"] and s2["attested_by"] == "a.accountant" and not s2["attestation_unverified"]
    assert len(fake.puts) == puts_before and all(c[0] in ("GET", "POST", "PUT") and (c[0] != "PUT" or "BankTransactions" in c[1]) for c in fake.calls)
    assert [c for c in fake.calls if c[0] == "PUT"] == [c for c in fake.calls if c[0] == "PUT"][:puts_before]   # no write after the post


def test_an_entry_edited_after_posting_is_reported_as_drift_and_stays_awaiting():
    prov, fake, _ = make()
    plan = xc.plan_from_fields(REQ, home_currency="usd")
    r = prov.create_object("journal_entry", dict(REQ))
    fake.human_reconcile("BankTransactions", r.external_id)
    assert prov.reconciliation_status(r.external_id, plan=plan)["state"] == xc.RECONCILED
    fake.data["BankTransactions"][r.external_id]["LineItems"][1]["AccountCode"] = "612"
    s = prov.reconciliation_status(r.external_id, plan=plan)
    assert s["drift"] is True and s["state"] == xc.AWAITING


def test_workflow_posts_awaits_the_human_and_reports_reconciled_only_when_xero_does():
    import agentic_os.integration.accounting_contract as ac
    b = ac.load_backends()[0]["xero"].make()
    sc = sample_scenario()
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    out = xr.run_reconciliation_ready(stripe, b.accounting, b.accounting, sc.payout_id)          # statements served by the file-supplied source
    assert out.state == xr.AWAITING and out.posted and out.recon.discharge.obligation.status == ObligationStatus.SATISFIED
    assert out.human_step and "Find & Match" in out.human_step and out.entry["balanced"] is True
    assert b.entry_count(sc.payout_id) == 1
    xr.confirm_human_reconciliation(b.accounting, out, confirmed_by="a.accountant")
    assert out.state == xr.AWAITING and out.confirmation["attestation_unverified"]
    b.extras["fake"].human_reconcile("BankTransactions", out.bank_transaction_id)
    xr.confirm_human_reconciliation(b.accounting, out, confirmed_by="a.accountant")
    assert out.state == xr.RECONCILED and out.human_step == ""
    b.close()


@pytest.mark.parametrize("mode", ["missing_fee", "deposit_short", "unknown_type"])
def test_workflow_posts_nothing_for_a_payout_that_does_not_reconcile(mode):
    import agentic_os.integration.accounting_contract as ac
    b = ac.load_backends()[0]["xero"].make()
    sc = broken_scenario(mode)
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    out = xr.run_reconciliation_ready(stripe, b.accounting, b.accounting, sc.payout_id)
    assert out.state == xr.NOT_POSTED and not out.posted and b.entry_count(sc.payout_id) == 0
    with pytest.raises(ValueError, match="nothing was posted"):
        xr.confirm_human_reconciliation(b.accounting, out)


def test_deposit_is_not_served_by_xero_and_says_so_unless_a_file_source_is_supplied():
    prov, _f, _ = make()
    with pytest.raises(IntegrationError) as e:
        prov.search_objects("deposit", {"payout_ref": "po_X"})
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED and "does not expose bank statement lines" in e.value.detail
    prov2, _f2, _ = make(deposit_source=lambda po: [{"id": "stmt_1", "payout_ref": po, "currency": "usd", "amount": 14808}])
    assert prov2.search_objects("deposit", {"payout_ref": "po_X"})[0].normalized_fields["amount"] == 14808


# ── payments ────────────────────────────────────────────────────────────────────────────────────────────
PAY = {"invoice_id": INV_ID, "account": BANK_ACCT_ID, "amount": 5000, "date": "2026-03-05", "reference": "Synthetic receipt"}


def test_payment_against_an_authorised_invoice_is_idempotent_read_back_twice_and_never_reconciled():
    prov, fake, _ = make()
    seed_invoice(fake)
    r = prov.execute_action("accounting.payment.create", dict(PAY))
    assert r.ok and r.fields["created"] and r.fields["amount"] == 5000 and r.fields["is_reconciled"] is False
    assert r.fields["invoice_amount_due_after"] == 7000 and r.fields["reconciliation"]["human_action_required"]
    (coll, body), = fake.puts
    assert coll == "Payments" and "IsReconciled" not in body and body["Amount"] == Decimal("50.00")
    again = prov.execute_action("accounting.payment.create", dict(PAY))
    assert again.ok and again.fields["created"] is False and len(fake.puts) == 1 and fake.data["Invoices"][INV_ID]["AmountDue"] == Decimal("70.00")
    assert prov.read_object("invoice", "INV-0001").normalized_fields["outstanding"] == 7000


@pytest.mark.parametrize("mut,why", [({"amount": 12001}, "larger than the amount due"), ({"date": "05/03/2026"}, "YYYY-MM-DD"),
                                     ({"amount": 0}, "positive integer"), ({"invoice_id": "nope"}, "GUID"), ({"account": "b@d"}, "AccountID or Code"),
                                     ({"reference": 'a"b'}, "quotes")])
def test_bad_payments_are_refused(mut, why):
    prov, fake, _ = make()
    seed_invoice(fake)
    with pytest.raises(IntegrationError, match=why):
        prov.execute_action("accounting.payment.create", {**PAY, **mut})
    assert fake.puts == []


@pytest.mark.parametrize("status", ["DRAFT", "PAID", "VOIDED"])
def test_a_payment_on_a_non_authorised_invoice_is_refused(status):
    prov, fake, _ = make()
    seed_invoice(fake, status=status)
    with pytest.raises(IntegrationError, match="only AUTHORISED"):
        prov.execute_action("accounting.payment.create", dict(PAY))
    assert fake.puts == []


def test_payment_is_approval_gated_and_a_reconciled_on_creation_payment_is_flagged():
    prov, fake, _ = make(approve=False)
    seed_invoice(fake)
    with pytest.raises(IntegrationError) as e:
        prov.execute_action("accounting.payment.create", dict(PAY))
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED and fake.puts == []
    # if Xero ever came back with the payment already reconciled, we stop and say so
    p2, f2, _ = make()
    seed_invoice(f2)
    orig = f2._make_Payments
    f2._make_Payments = lambda o: {**orig(o), "IsReconciled": True}
    with pytest.raises(IntegrationError, match="already marked reconciled"):
        p2.execute_action("accounting.payment.create", dict(PAY))


# ── manual journals and credit notes ────────────────────────────────────────────────────────────────────
JNL = {"narration": "Reclass processor suspense", "date": "2026-03-10",
       "lines": [{"account_code": "613", "amount": 2500, "description": "Dr suspense"}, {"account_code": "611", "amount": -2500, "description": "Cr refunds"}]}


def test_manual_journal_posts_balanced_on_non_bank_accounts_idempotently_and_refuses_bank_lines():
    prov, fake, _ = make()
    r = prov.execute_action("accounting.manual_journal.create", dict(JNL))
    assert r.ok and r.fields["created"] and r.fields["balanced"] and r.fields["status"] == "POSTED"
    (coll, body), = fake.puts
    assert coll == "ManualJournals" and [Decimal(str(l["LineAmount"])) for l in body["JournalLines"]] == [Decimal("25.00"), Decimal("-25.00")]
    assert prov.execute_action("accounting.manual_journal.create", dict(JNL)).fields["created"] is False and len(fake.puts) == 1
    bank_line = {**JNL, "lines": [{"account_code": "090", "amount": 2500}, {"account_code": "611", "amount": -2500}]}
    with pytest.raises(IntegrationError, match="bank account"):
        prov.execute_action("accounting.manual_journal.create", bank_line)
    unbalanced = {**JNL, "lines": [{"account_code": "613", "amount": 2500}, {"account_code": "611", "amount": -2400}]}
    with pytest.raises(IntegrationError, match="does not balance"):
        prov.execute_action("accounting.manual_journal.create", unbalanced)
    assert len(fake.puts) == 1
    denied, f2, _ = make(approve=False)
    with pytest.raises(IntegrationError):
        denied.execute_action("accounting.manual_journal.create", dict(JNL))
    assert f2.puts == []


def test_credit_note_posts_idempotently_and_is_read_back():
    prov, fake, _ = make()
    cn = {"type": "ACCREC", "contact_id": CONTACT, "date": "2026-03-10", "amount": 2500, "account_code": "200", "description": "Refund INV-0001",
          "reference": "Synthetic refund"}
    r = prov.execute_action("accounting.credit_note.create", dict(cn))
    assert r.ok and r.fields["created"] and r.fields["amount"] == 2500 and r.fields["status"] == "AUTHORISED"
    assert prov.execute_action("accounting.credit_note.create", dict(cn)).fields["created"] is False and len(fake.puts) == 1
    with pytest.raises(IntegrationError, match="non-bank"):
        prov.execute_action("accounting.credit_note.create", {**cn, "account_code": "090", "reference": "other"})
    denied, f2, _ = make(approve=False)
    with pytest.raises(IntegrationError):
        denied.execute_action("accounting.credit_note.create", dict(cn))
    assert f2.puts == []


# ── reads ───────────────────────────────────────────────────────────────────────────────────────────────
def test_fixture_shapes_normalise_to_minor_units_whitelisted_fields_and_iso_dates():
    inv = xc.normalise_entity("invoice", load("invoice_authorised.fixture.json")["Invoices"][0])
    assert inv["amount"] == 12000 and inv["amount_due"] == 12000 and inv["date"] == "2026-03-01" and inv["due_date"] == "2026-03-31"
    assert inv["contact"] == CONTACT and "SomeNewField" not in inv and "_note" not in inv
    pay = xc.normalise_entity("payment", load("payment.fixture.json")["Payments"][0])
    assert pay["amount"] == 5000 and pay["invoice"] == INV_ID and pay["account_code"] == "090" and pay["is_reconciled"] is False
    bt = xc.normalise_bank_transaction(load("bank_transaction_receive.fixture.json")["BankTransactions"][0], accounts=ACC)
    assert bt["balanced"] and bt["amount"] == 14808 and bt["payout"] == "po_FX0001" and bt["total_matches_lines"]
    assert {(l["role"], l["side"], l["amount"]) for l in bt["lines"]} >= {("bank", "debit", 14808), ("processor_clearing", "credit", 38000),
                                                                           ("dispute_hold", "debit", 18000), ("refund_settlement", "debit", 2500)}
    assert bt["open_items"][0]["invoice_ref"] == "1003" and bt["reconciliation"]["state"] == xc.AWAITING
    tenants = xc.list_connections(lambda m, u, h, b: (200, {}, load("connections.fixture.json")), "tok")
    assert tenants == [{"tenant_id": "7c9d5b56-0c2e-4f6a-9d11-0a0a0a0a0a01", "tenant_type": "ORGANISATION", "tenant_name": "Synthetic Demo Co"}]
    assert "Account code '999'" in xc._errors(load("error_validation.fixture.json"))


def test_a_total_that_disagrees_with_the_lines_is_not_balanced():
    raw = load("bank_transaction_receive.fixture.json")["BankTransactions"][0]
    raw["Total"] = Decimal("148.09")
    assert xc.normalise_bank_transaction(raw, accounts=ACC)["balanced"] is False
    raw2 = load("bank_transaction_receive.fixture.json")["BankTransactions"][0]
    raw2["Status"] = "DELETED"
    assert xc.normalise_bank_transaction(raw2, accounts=ACC)["balanced"] is False
    raw3 = load("bank_transaction_receive.fixture.json")["BankTransactions"][0]
    raw3["BankAccount"] = {"AccountID": "9" * 8 + "-0000-4000-8000-000000000009", "Code": "091"}
    assert xc.normalise_bank_transaction(raw3, accounts=ACC)["balanced"] is False


def test_listing_paginates_with_page_and_pagesize_and_filters_are_whitelisted_and_typed():
    prov, fake, _ = make()
    for i in range(1, 251):
        iid = f"{i:08x}-0000-4000-8000-000000000000"
        seed_invoice(fake, iid=iid, number=f"INV-{i:04d}")
    rows = prov.search_objects("invoice", {})
    assert len(rows) == 250
    pages = [c[1] for c in fake.calls if c[0] == "GET" and "/Invoices" in c[1]]
    assert [("page=%d" % n) in u for n, u in zip((1, 2, 3), pages)] == [True, True, True] and all("pageSize=100" in u for u in pages)
    for bad in ({"Id; drop": "1"}, {"Status": 'x" OR 1==1 OR Status=="'}):
        with pytest.raises(IntegrationError):
            prov.search_objects("invoice", bad)
    assert xc.build_where({"Type": "RECEIVE", "Date": (">=", __import__("datetime").date(2026, 3, 1)), "IsX": True,
                           "Contact.ContactID": xc.Guid(CONTACT)}) == f'Type=="RECEIVE" AND Date>=DateTime(2026,03,01) AND IsX==true AND Contact.ContactID==Guid("{CONTACT}")'


@pytest.mark.parametrize("kind", sorted(xc.READ_ENTITIES))
def test_every_required_entity_reads_by_id_and_unknown_ids_are_none(kind):
    prov, fake, _ = make()
    coll, idf, _ = xc.READ_ENTITIES[kind]
    rid = "a1111111-1111-4111-8111-111111111111"
    fake.data[coll][rid] = {idf: rid, "Status": "ACTIVE", "Code": "001", "Name": "x", "Type": "BANK", "Class": "ASSET", "Total": Decimal("1.50"),
                            "LineItems": [], "JournalLines": [], "BankAccount": {"Code": "090"}, "Invoice": {}, "Account": {}}
    pre = "id:" if kind == "invoice" else ""                                   # an invoice is read by its number unless "id:" is given
    assert prov.read_object(kind, pre + rid).normalized_fields["id"] == rid
    assert prov.read_object(kind, pre + "b2222222-2222-4222-8222-222222222222") is None
    with pytest.raises(IntegrationError):
        prov.read_object(kind, pre + "not-a-guid")


def test_invoice_outstanding_nets_the_credit_note_tagged_for_it():
    prov, fake, _ = make()
    seed_invoice(fake, due="0.00")
    fake.data["Invoices"][INV_ID]["Status"] = "PAID"
    fake.data["CreditNotes"]["c5555555-5555-4555-8555-555555555555"] = {
        "CreditNoteID": "c5555555-5555-4555-8555-555555555555", "Type": "ACCREC", "Status": "AUTHORISED", "Total": Decimal("25.00"),
        "RemainingCredit": Decimal("25.00"), "Reference": "redevops:credit-for=INV-0001;", "Contact": {"ContactID": CONTACT, "Name": "x"}}
    v = prov.read_object("invoice", "INV-0001").normalized_fields
    assert v["outstanding"] == -2500 and v["status"] == "Credit" and v["credit_held"] == 2500


# ── OAuth: rotation, Basic auth, tenant header ──────────────────────────────────────────────────────────
def test_refresh_token_rotation_is_persisted_before_use_and_used_for_the_next_refresh():
    prov, fake, store = make()
    assert prov.health().healthy and fake.refresh_count == 1
    assert store.load()["refresh_token"] == "FIXTURE-REFRESH-TOKEN-1" and store.saves == 1
    prov.clock.t += 7200
    assert prov.health().healthy and fake.refresh_count == 2                  # the fake rejects the old token: this proves it
    assert store.load()["refresh_token"] == "FIXTURE-REFRESH-TOKEN-2"


def test_a_failed_persist_is_loud_leaks_nothing_and_is_retried_before_anything_else():
    store = xc.MemoryTokenStore({"refresh_token": "FIXTURE-REFRESH-TOKEN-0", "tenant_id": TENANT_ID()}, fail_saves=1)
    prov, fake, _ = make(fake=FakeXero(), store=store)
    with pytest.raises(IntegrationError) as e:
        prov.read_object("invoice", "INV-0001")
    assert "FIXTURE" not in str(e.value) and "could not be persisted" in str(e.value)
    assert prov._c._tokens.pending is not None
    calls = len(fake.calls)
    assert prov.read_object("invoice", "INV-0001") is None                       # the pending record is saved first, then the call proceeds
    assert store.load()["refresh_token"] == "FIXTURE-REFRESH-TOKEN-1" and fake.refresh_count == 1 and len(fake.calls) > calls


def TENANT_ID():
    from agentic_os.integration.providers.xero_fake import TENANT
    return TENANT


def test_a_stale_refresh_token_means_unhealthy_auth_not_a_crash():
    prov, *_ = make(refresh="FIXTURE-REFRESH-TOKEN-OLD")
    h = prov.health()
    assert not h.auth_ok and h.detail == "auth_revoked"
    with pytest.raises(IntegrationError) as e:
        prov.read_object("invoice", "INV-0001")
    assert e.value.code is IntegrationErrorCode.AUTH_REVOKED and "FIXTURE-REFRESH-TOKEN" not in str(e.value)


def test_token_call_uses_basic_auth_and_keeps_the_secret_out_of_the_body():
    prov, fake, _ = make()
    prov.health()
    call = [c for c in fake.calls if c[1] == xc.TOKEN_URL][0]
    assert call[2]["Authorization"] == xc.basic_auth_header("FIXTURE-CLIENT-ID", "FIXTURE-CLIENT-SECRET")
    assert b"FIXTURE-CLIENT-SECRET" not in call[3] and b"client_id" not in call[3] and b"grant_type=refresh_token" in call[3]
    assert xc.TOKEN_URL.startswith("https://identity.xero.com/") and xc.AUTHORIZE_URL.startswith("https://login.xero.com/")


def test_a_401_on_a_token_that_looked_valid_refreshes_once_and_retries():
    prov, fake, _ = make()
    prov.health()
    fake.valid_access.clear()                                                  # revoked server side
    assert prov.health().healthy and fake.refresh_count == 2


def test_the_wrong_tenant_is_refused_by_xero_and_the_header_is_always_sent():
    prov, fake, _ = make()
    prov.health()
    assert all(c[2].get("xero-tenant-id") == fake.tenant for c in fake.calls if c[1].startswith(xc.API_BASE))
    with pytest.raises(xc.XeroError):
        xc.XeroClient(tokens=prov._c._tokens, request=as_request(fake), tenant_id="not-a-guid")


# ── rate limits ─────────────────────────────────────────────────────────────────────────────────────────
def test_a_minute_limit_429_waits_retry_after_then_succeeds_and_headers_are_recorded():
    prov, fake, _ = make()
    prov.health()
    fake.script = [(429, {"Retry-After": "7", "X-Rate-Limit-Problem": "minute"})]
    assert prov.read_object("invoice", "INV-0001") is None
    assert prov.sleeps == [7.0] and prov._c.limits.throttled == 1
    assert prov._c.limits.min_remaining == 59 and prov._c.limits.day_remaining == 4999 and prov._c.limits.app_min_remaining == 9999


def test_a_429_on_a_write_is_retried_with_the_same_idempotency_key_and_posts_once():
    prov, fake, _ = make()
    fake.script = [(200, {}), (200, {}), (200, {}), (429, {"Retry-After": "2", "X-Rate-Limit-Problem": "minute"})]
    r = prov.create_object("journal_entry", dict(REQ))
    assert r.ok and len(fake.data["BankTransactions"]) == 1
    keys = [c[2]["Idempotency-Key"] for c in fake.calls if c[0] == "PUT"]
    assert len(keys) >= 1 and len(set(keys)) == 1 and 2.0 in prov.sleeps


def test_the_daily_limit_stops_without_sleeping_and_later_calls_make_no_network_call():
    prov, fake, _ = make()
    prov.health()
    fake.script = [(429, {"Retry-After": "3600", "X-Rate-Limit-Problem": "day"})]
    with pytest.raises(IntegrationError) as e:
        prov.read_object("invoice", "INV-0001")
    assert e.value.code is IntegrationErrorCode.RATE_LIMITED and prov.sleeps == []
    n = len(fake.calls)
    with pytest.raises(IntegrationError) as e2:
        prov.read_object("invoice", "INV-0001")
    assert e2.value.code is IntegrationErrorCode.RATE_LIMITED and len(fake.calls) == n


def test_a_long_minute_retry_after_is_returned_to_the_caller_not_slept_through_and_repeated_429s_give_up():
    prov, fake, _ = make()
    prov.health()
    fake.script = [(429, {"Retry-After": "300", "X-Rate-Limit-Problem": "minute"})]
    with pytest.raises(xc.XeroError) as e:
        prov._c.list("invoice")
    assert e.value.code == "rate_limited" and e.value.retry_after == 300.0 and prov.sleeps == []
    fake.script = [(429, {"Retry-After": "1"})] * 10
    with pytest.raises(xc.XeroError) as e2:
        prov._c.list("invoice")
    assert e2.value.code == "rate_limited" and len(prov.sleeps) == 3           # the retry budget, then give up


def test_errors_are_normalised_and_retry_only_when_safe():
    prov, fake, _ = make()
    prov.health()
    fake.script = [(403, {})]
    with pytest.raises(IntegrationError) as e:
        prov.read_object("invoice", "INV-0001")
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED
    fake.script = [(500, {}), (500, {}), (200, {})]
    assert prov.read_object("invoice", "INV-0001") is None                    # a GET is retried through 5xx
    fake.script = [(500, {})] * 5
    prov2, fake2, _ = make()
    prov2._c._retries = 0
    fake2.script = [(200, {}), (200, {}), (200, {}), (500, {})]
    with pytest.raises(IntegrationError):
        prov2.create_object("journal_entry", dict(REQ))


# ── no credential leak ──────────────────────────────────────────────────────────────────────────────────
def test_no_credential_in_any_result_error_observation_or_repr():
    prov, fake, store = make()
    seed_invoice(fake)
    outs = [repr(prov.create_object("journal_entry", dict(REQ))), repr(prov.execute_action("accounting.payment.create", dict(PAY))),
            repr(prov.health()), repr(prov.read_object("invoice", "INV-0001")), repr(prov.describe_capabilities())]
    for call in (lambda: prov.create_object("journal_entry", {**REQ, "amount": 1}), lambda: prov.execute_action("accounting.payment.create", {**PAY, "amount": 10**6})):
        try:
            call()
        except IntegrationError as e:
            outs.append(repr(e) + str(e))
    stale, *_ = make(refresh="FIXTURE-REFRESH-TOKEN-OLD")
    outs.append(repr(stale.health()))
    text = "\n".join(outs)
    for s in SECRETS + ("FIXTURE-REFRESH-TOKEN-OLD",):
        assert s not in text
    # the 401-with-secret-in-the-error path is scrubbed too
    prov._c._tokens.force_refresh()
    secret = store.load()["access_token"]
    assert prov._c._tokens.scrub(f"echo {secret} {fake.client_secret}") == "echo «redacted» «redacted»"


def test_provider_data_is_not_written_anywhere(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    prov, fake, _ = make()
    prov.create_object("journal_entry", dict(REQ))
    prov.search_objects("account", {})
    assert [f for f in tmp_path.rglob("*") if f.is_file()] == []


def test_file_token_store_is_0600_atomic_and_round_trips(tmp_path):
    st = xc.FileTokenStore(str(tmp_path / "d" / "t.json"))
    st.save({"refresh_token": "R1", "access_token": "A1"})
    assert st.load()["refresh_token"] == "R1"
    assert oct((tmp_path / "d" / "t.json").stat().st_mode & 0o777) == "0o600" and oct((tmp_path / "d").stat().st_mode & 0o777) == "0o700"
    assert [p.name for p in (tmp_path / "d").iterdir()] == ["t.json"]


# ── provider data-use policy (Xero declared in the schema) ──────────────────────────────────────────────
def test_xero_policy_denies_training_model_egress_learning_and_third_party_supply_for_everything_it_returns():
    reg = default_registry()
    pol = reg.resolve("xero", "accounting.invoice.read")
    assert pol.known and pol.dim("model_training_fine_tuning").value is Tri.PROHIBITED
    assert "provider_use_case_approved" in pol.dim("operational_use").conditions                       # cl. 8
    assert pol.dim("external_model_provider_disclosure").value is Tri.RESTRICTED                      # cl. 7(b)(ii) consent...
    assert "associated_user_consent" in pol.dim("external_model_provider_disclosure").conditions
    for w in xp.WRITE_CAPS:
        assert "human_approved" in reg.resolve("xero", w).dim("operational_use").conditions
    g = DataUseGate()
    prov, fake, _ = make()
    seed_invoice(fake)
    obs = prov.read_object("invoice", "INV-0001")
    tagged = g.tag("xero", "accounting.invoice.read", obs.normalized_fields)
    base = ("customer_authorised_connection", "application_purpose_only", "provider_use_case_approved")
    assert not g.check_model_egress(tagged, destination_kind="external_model", conditions=base).allowed         # ...and unreviewed => denied
    assert not g.check_model_egress(tagged, destination_kind="external_model", conditions=base + ("associated_user_consent", "written_agreement_with_recipient",
                                                                                                  "destination_no_training", "destination_zero_retention")).allowed
    for kind in ("training", "adaptive", "pooling"):
        assert not g.check_learning(tagged, kind=kind, conditions=base).allowed
    # NOTE (engine behaviour, not changed here): the retention dimension is only evaluated when the caller states a retention class
    # above transient, so an export to a third party must state "persistent" -- a bare check_export() is allowed under operational_use.
    assert not g.check_export(tagged, destination_kind="third_party_system", retention_class="persistent", conditions=base).allowed
    assert not g.check_persist(tagged, retention_class="persistent", conditions=base).allowed
    # data derived from Xero data inherits the restriction
    assert not g.check_learning(g.derive({"n": 1}, tagged, transform="count"), kind="training", conditions=base).allowed
    # synthetic fixtures are exempt and say so
    from agentic_os.integrations.business.data_use import synthetic_label  # noqa: F401


# ── the shared core is byte-identical to redevops-connectors' copy ──────────────────────────────────────
def test_core_file_is_pinned():
    pin = Path(__file__).parent / "fixtures" / "xero" / "CORE_SHA256"
    sha, name = pin.read_text().split()
    assert name == "xero_core.py"
    assert sha == hashlib.sha256(Path(xc.__file__).read_bytes()).hexdigest(), "xero_core.py changed: sync redevops-connectors and this pin"
