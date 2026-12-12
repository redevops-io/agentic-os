"""ERPNext accounting backend: what the parity suite cannot say because it is ERPNext-specific.

The parity suite (tests/test_payout_reconciliation_parity.py) already proves the shared contract. Here: the governed
``books.post_payment_entry`` gate, account-mapping guards, idempotency/draft handling, silent-corruption detection,
the request shapes sent to Frappe, and the provider's handling of hostile/odd responses. Everything runs against the
stateful fake Frappe (agentic_os/integration/providers/erpnext_fake.py): FIXTURE evidence, nothing live.
"""
from __future__ import annotations

import json

import pytest

pytest.importorskip("books.core", reason="apps/ is not on sys.path (PYTHONPATH=$PWD:$PWD/apps)")

from agentic_os.integration import ExceptionCategory, ObligationStatus
from agentic_os.integration.accounting_contract import ClearingEntryError, build_clearing_entry
from agentic_os.integration.accounting_fixture import PAYOUT_ID, sample_scenario
from agentic_os.integration.experiments.payout_reconciliation import run_payout_reconciliation
from agentic_os.integration.provider import IntegrationError, IntegrationErrorCode
from agentic_os.integration.providers import erpnext_fake as fk
from agentic_os.integration.providers.erpnext_accounting import (
    ErpnextAccountingProvider, PayoutAccounts, parity_backend, valid_name,
)
from agentic_os.integration.testkit import seed_providers

APPROVED = {"_approval": {"approved": True}}


@pytest.fixture()
def rig():
    b = parity_backend().make()
    sc = sample_scenario()
    b.seed(sc)
    stripe, _bank, _acct = seed_providers(sc.payout)
    yield b, b.extras["fake"], b.extras["core"], stripe, sc
    b.close()


def _payload(sc):
    return {"id": f"je_{sc.payout_id}", "payout": sc.payout_id, "currency": "usd", "amount": sc.payout.net_amount,
            "components": [{"id": t.id, "type": t.type, "amount": t.amount, "invoice_ref": t.invoice_ref}
                           for t in sc.payout.txns]}


def test_the_capability_stages_without_an_approval_and_writes_nothing(rig):
    b, fake, core, stripe, sc = rig
    res = core.post_payment_entry({"entry": _payload(sc)})
    assert res["status"] == "pending_approval" and res["payment_entry_posted"] is False
    assert fake.docs["Journal Entry"] == {}
    assert not any(m in ("POST", "PUT") for m, _ in fake.requests) and fake.requests == []   # not even a lookup
    # through the workflow: the provider turns a staged capability into a durable ACTION_FAILED, not a silent success
    b.extras["op"]  # operator exists
    poster_less = ErpnextAccountingProvider(fk.BASE_URL, token="k:s", transport=fake.transport,
                                            accounts=PayoutAccounts(fk.ROLE_ACCOUNTS),
                                            poster=lambda body: b.extras["op"].invoke("books.post_payment_entry", body))
    out = run_payout_reconciliation(stripe, poster_less, poster_less, sc.payout_id)
    assert out.reconciliation.reconciled and not out.ok
    assert out.discharge.exception.category == ExceptionCategory.ACTION_FAILED
    assert "pending_approval" in out.discharge.exception.detail and fake.docs["Journal Entry"] == {}


def test_a_provider_without_a_governed_poster_cannot_post(rig):
    b, fake, core, stripe, sc = rig
    p = ErpnextAccountingProvider(fk.BASE_URL, token="k:s", transport=fake.transport, accounts=PayoutAccounts(fk.ROLE_ACCOUNTS))
    with pytest.raises(IntegrationError) as e:
        p.create_object("journal_entry", _payload(sc))
    assert e.value.code == IntegrationErrorCode.PERMISSION_DENIED
    for call in (lambda: p.create_object("invoice", {"id": "x"}), lambda: p.update_object("invoice", "x", {}),
                 lambda: p.execute_action("accounting.journal.create", {})):
        with pytest.raises(IntegrationError):
            call()
    assert fake.docs["Journal Entry"] == {}


def test_request_shapes_sent_to_frappe(rig):
    b, fake, core, stripe, sc = rig
    posted = []
    orig = fake._handle
    fake._handle = lambda m, u, h, body, params=None: (posted.append((m, u, body)), orig(m, u, h, body, params))[1]
    res = core.post_payment_entry({"entry": _payload(sc), **APPROVED, "idempotency_key": "k1"})
    assert res["status"] == "done" and res["payment_entry_posted"] is True and res["readback"]["balanced"] is True
    writes = [(m, u.split("/api/resource/")[1], body) for m, u, body in posted if m in ("POST", "PUT")]
    assert [m for m, _, _ in writes] == ["POST", "PUT"] and all(u.startswith("Journal%20Entry") for _, u, _ in writes)
    create, submit = writes[0][2], writes[1][2]
    assert submit == {"docstatus": 1}
    assert create["doctype"] == "Journal Entry" and create["company"] == fk.COMPANY
    assert f"[je:je_{PAYOUT_ID}]" in create["user_remark"] and "[idem:" in create["user_remark"]
    rows = create["accounts"]
    assert sum(r["debit_in_account_currency"] for r in rows) == pytest.approx(10000.00)
    by = {r["account"]: r for r in rows if r["debit_in_account_currency"] and "[role=processor_fees]" not in r["user_remark"]}
    refund = by["Debtors - SYN"]
    assert (refund["party_type"], refund["party"], refund["reference_type"], refund["reference_name"]) == (
        "Customer", "Customer of SYN-INV-B", "Sales Invoice", "SYN-INV-B") and refund["debit_in_account_currency"] == 250.0
    hold = by["Disputed Funds Held - SYN"]                       # the open item: no party, no write-off
    assert hold["debit_in_account_currency"] == 180.0 and "party" not in hold and "[inv=SYN-INV-C]" in hold["user_remark"]
    assert not any(r["account"] == "Sales - SYN" for r in rows)  # no revenue touched
    assert {r["account"]: r["credit_in_account_currency"] for r in rows if r["credit_in_account_currency"]} == {
        "Stripe Clearing - SYN": 10000.0}


@pytest.mark.parametrize("override,needle", [
    ({"refund_settlement": "Sales - SYN"}, "Income"),
    ({"processor_fees": "Bank - SYN"}, "Expense account"),
    ({"dispute_hold": "Debtors - SYN"}, "party account"),
    ({"dispute_hold": "Stripe Clearing - SYN"}, "same account"),
    ({"bank": "Stripe Clearing - SYN"}, "Bank/Cash"),
    ({"bank": "No Such - SYN"}, "not in the chart"),
])
def test_unsafe_account_mappings_are_refused_before_anything_is_written(rig, override, needle):
    b, fake, core, stripe, sc = rig
    core.PAYOUT_ACCOUNTS = {**fk.ROLE_ACCOUNTS, **override}
    res = core.post_payment_entry({"entry": _payload(sc), **APPROVED})
    assert res["status"] == "error" and needle in res["error"] and res["payment_entry_posted"] is False
    assert fake.docs["Journal Entry"] == {}


def test_a_missing_role_mapping_is_refused(rig):
    b, fake, core, stripe, sc = rig
    core.PAYOUT_ACCOUNTS = {k: v for k, v in fk.ROLE_ACCOUNTS.items() if k != "dispute_hold"}
    res = core.post_payment_entry({"entry": _payload(sc), **APPROVED})
    assert res["status"] == "error" and "no account configured for role 'dispute_hold'" in res["error"]


def test_idempotency_same_request_dedupes_changed_request_is_refused(rig):
    b, fake, core, stripe, sc = rig
    first = core.post_payment_entry({"entry": _payload(sc), **APPROVED, "idempotency_key": "k"})
    again = core.post_payment_entry({"entry": _payload(sc), **APPROVED, "idempotency_key": "k"})
    assert first["entry"] == again["entry"] and again["deduplicated"] is True and b.entry_count(PAYOUT_ID) == 1
    changed = _payload(sc)
    changed["components"] = [c for c in changed["components"] if c["type"] != "fee"][:] + \
        [{"id": "f", "type": "fee", "amount": 32930, "invoice_ref": ""}]
    other = core.post_payment_entry({"entry": changed, **APPROVED, "idempotency_key": "k"})
    assert other["status"] == "error" and other["error_type"] == "idempotency_conflict"
    assert b.entry_count(PAYOUT_ID) == 1 and first["readback"]["balanced"]


def test_failed_submit_retains_a_draft_claims_nothing_and_a_retry_finishes_the_same_draft(rig):
    b, fake, core, stripe, sc = rig
    fake.fail_submit = True
    res = core.post_payment_entry({"entry": _payload(sc), **APPROVED, "idempotency_key": "k"})
    assert res["status"] == "error" and res["payment_entry_posted"] is False and res["retained"]["docstatus"] == 0
    assert b.invoice_outstanding("SYN-INV-B") == -25000                  # nothing reached the ledger
    fake.fail_submit = False
    done = core.post_payment_entry({"entry": _payload(sc), **APPROVED, "idempotency_key": "k"})
    assert done["payment_entry_posted"] is True and done["entry"] == res["retained"]["name"]
    assert b.entry_count(PAYOUT_ID) == 1 and b.invoice_outstanding("SYN-INV-B") == 0


def test_silent_corruption_is_caught_by_read_back_not_reported_as_success(rig):
    b, fake, core, stripe, sc = rig
    fake.drop_row_on_submit = True                                        # the store loses a row after "success"
    res = core.post_payment_entry({"entry": _payload(sc), **APPROVED})
    assert res["status"] == "error" and res["error_type"] == "readback_mismatch" and res["payment_entry_posted"] is False
    assert res["readback"]["balanced"] is False
    # through the workflow the obligation is not satisfied either way
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    assert not out.ok and out.discharge.obligation.status != ObligationStatus.SATISFIED


def test_workflow_read_back_detects_an_entry_edited_in_the_books_afterwards(rig):
    b, fake, core, stripe, sc = rig
    out = run_payout_reconciliation(stripe, b.accounting, b.accounting, sc.payout_id)
    assert out.ok, out.discharge.exception.detail
    je = next(iter(fake.docs["Journal Entry"].values()))
    je["accounts"][0]["debit_in_account_currency"] = 9240.69             # someone edits a posted row
    obs = b.accounting.read_object("journal_entry", f"je_{PAYOUT_ID}")
    assert obs.normalized_fields["balanced"] is False and obs.normalized_fields["amount"] == 924069


def test_cancelling_the_entry_via_the_existing_reversal_restores_the_books(rig):
    b, fake, core, stripe, sc = rig
    res = core.post_payment_entry({"entry": _payload(sc), **APPROVED})
    assert core.reverse_entry({"entry": res["entry"]})["status"] == "pending_approval"      # reversal is gated too
    rev = core.reverse_entry({"entry": res["entry"], **APPROVED})
    assert rev["reversed"] is True
    assert b.entry_count(PAYOUT_ID) == 0 and b.invoice_outstanding("SYN-INV-B") == -25000
    assert b.accounting.read_object("journal_entry", f"je_{PAYOUT_ID}") is None


@pytest.mark.parametrize("bad", ["../etc/passwd", "a/b", "x" * 200, "", "SYN INV\n"])
def test_hostile_identifiers_never_reach_a_request(rig, bad):
    b, fake, core, stripe, sc = rig
    before = len(fake.requests)
    assert b.accounting.read_object("invoice", bad) is None
    assert b.accounting.search_objects("deposit", {"payout_ref": bad}) == []
    assert b.accounting.search_objects("payment", {"invoice_ref": bad}) == []
    assert len(fake.requests) == before and not valid_name(bad)
    res = core.post_payment_entry({"entry": {**_payload(sc), "id": bad or "x/y"}, **APPROVED})
    assert res["status"] == "error" and fake.docs["Journal Entry"] == {}


def _provider(transport):
    return ErpnextAccountingProvider(fk.BASE_URL, token="k:s", transport=transport, accounts=PayoutAccounts(fk.ROLE_ACCOUNTS))


@pytest.mark.parametrize("status,code", [(401, IntegrationErrorCode.AUTH_EXPIRED), (403, IntegrationErrorCode.PERMISSION_DENIED),
                                         (429, IntegrationErrorCode.RATE_LIMITED), (503, IntegrationErrorCode.PROVIDER_UNAVAILABLE)])
def test_http_errors_map_to_normalized_codes(status, code):
    with pytest.raises(IntegrationError) as e:
        _provider(lambda *a: (status, {})).read_object("invoice", "SYN-INV-A")
    assert e.value.code == code


@pytest.mark.parametrize("resp", [{"data": "x"}, {"data": [1]}, ["not", "a", "dict"], {"data": {"grand_total": "12.345", "currency": "USD"}},
                                  {"data": {"grand_total": "abc"}}, {"data": {"grand_total": 1e999}}])
def test_untrusted_responses_are_shape_and_precision_checked(resp):
    with pytest.raises(IntegrationError) as e:
        _provider(lambda *a: (200, resp)).read_object("invoice", "SYN-INV-A")
    assert e.value.code == IntegrationErrorCode.SCHEMA_CHANGED


def test_two_live_entries_for_one_id_are_a_conflict_not_a_guess():
    def t(method, url, headers, body):
        if "Journal%20Entry" in url and "?" in url:
            return 200, {"data": [{"name": "A", "user_remark": "[je:je_x]"}, {"name": "B", "user_remark": "[je:je_x]"}]}
        return 200, {"data": {}}
    with pytest.raises(IntegrationError) as e:
        _provider(t).read_object("journal_entry", "je_x")
    assert e.value.code == IntegrationErrorCode.CONFLICT


def test_clearing_entry_refuses_a_refund_without_an_invoice():
    with pytest.raises(ClearingEntryError):
        build_clearing_entry({"payout": "p", "amount": 90, "components": [
            {"id": "c", "type": "charge", "amount": 100}, {"id": "r", "type": "refund", "amount": 10}]})
    assert json.dumps(fk.ROLE_ACCOUNTS)
