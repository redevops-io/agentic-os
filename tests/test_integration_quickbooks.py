"""QuickBooks Online provider — contract tests against RECORDED-STYLE FIXTURES and a stateful fake that enforces
Intuit's documented protocol rules (refresh-token rotation, requestid replay, DocNumber uniqueness). Hand-written from
the public documentation; NOTHING here ran against a live QuickBooks company or the live Intuit token endpoint.

Run:  PYTHONPATH=$PWD:$PWD/apps pytest -p no:cacheprovider tests/test_integration_quickbooks.py -q
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import urllib.parse
from decimal import Decimal
from pathlib import Path

import pytest

from agentic_os.integration import IntegrationProvider, IntegrationError, IntegrationErrorCode, ObligationStatus
from agentic_os.integration.experiments.payout_reconciliation import run_payout_reconciliation
from agentic_os.integration.provider import InMemoryIntegrationProvider, is_known_capability
from agentic_os.integration.providers import QuickBooksIntegrationProvider, StripePayoutsProvider
from agentic_os.integration.providers import quickbooks_core as qc
from agentic_os.integration.providers.quickbooks import approve_fingerprints, deny_all
from agentic_os.integration.providers.quickbooks_fake import FakeQuickBooks
from tests._stripe_qbo_fakes import FakeStripe, deck_shaped_payout, load

ACC = qc.Accounts(bank="35", clearing="36", fees="80", refunds="81", dispute_hold="82", adjustment="83")
SECRETS = ("FIXTURE-CLIENT-SECRET", "FIXTURE-REFRESH-TOKEN-0", "FIXTURE-REFRESH-TOKEN-1", "FIXTURE-REFRESH-TOKEN-2",
           "FIXTURE-ACCESS-TOKEN-1", "FIXTURE-ACCESS-TOKEN-2")


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _env(fake: FakeQuickBooks, **extra):
    e = {"QUICKBOOKS_REALM_ID": fake.realm, "QUICKBOOKS_ENVIRONMENT": fake.env, "QUICKBOOKS_CLIENT_ID": fake.client_id,
         "QUICKBOOKS_CLIENT_SECRET": fake.client_secret, "QUICKBOOKS_REFRESH_TOKEN": "FIXTURE-REFRESH-TOKEN-0"}
    e.update(extra)
    return e


def make(fake=None, *, approval=deny_all, store=None, clock=None, **env):
    fake = fake or FakeQuickBooks()
    store = store or qc.MemoryTokenStore()
    clock = clock or Clock()

    def request(method, url, headers, body):
        if "oauth.platform.intuit.com" in url:
            return fake.token(url, headers, body)
        return fake(method, url, headers, body)
    prov = QuickBooksIntegrationProvider.from_env(accounts=ACC, approval=approval, store=store, request=request,
                                                  env=_env(fake, **env), sleep=lambda s: None, clock=clock)
    return prov, fake, store, clock


def _components(refund_ref="1001"):
    return [
        {"id": "txn_FX0001", "type": "charge", "amount": 12000, "invoice_ref": "1001"},
        {"id": "txn_FX0002", "type": "charge", "amount": 8000, "invoice_ref": "1002"},
        {"id": "txn_FX0003", "type": "charge", "amount": 18000, "invoice_ref": "1003"},
        {"id": "txn_FX0001:fee", "type": "fee", "amount": 378, "invoice_ref": ""},
        {"id": "txn_FX0002:fee", "type": "fee", "amount": 262, "invoice_ref": ""},
        {"id": "txn_FX0003:fee", "type": "fee", "amount": 552, "invoice_ref": ""},
        {"id": "txn_FX0004", "type": "refund", "amount": 2500, "invoice_ref": refund_ref},
        {"id": "txn_FX0005", "type": "dispute", "amount": 18000, "invoice_ref": "1003"},
        {"id": "txn_FX0005:fee", "type": "fee", "amount": 1500, "invoice_ref": ""}]


def _fields(payout="po_FX0001", components=None, net=14808, **extra):
    comps = _components() if components is None else components
    tot: dict = {}
    for c in comps:
        tot[c["type"]] = tot.get(c["type"], 0) + c["amount"]
    return {"id": f"je_{payout}", "payout": payout, "amount": net, "currency": "usd", "balanced": True,
            "lines": tot, "components": comps, **extra}


def _plan(**kw):
    return qc.plan_from_fields(_fields(**kw), home_currency="usd")


def _seed_fixture_invoices(fake):
    fake.entities["Invoice"] = {
        "11": {"Id": "11", "SyncToken": "0", "DocNumber": "1001", "TotalAmt": Decimal("120.00"), "Balance": Decimal("0"), "CustomerRef": {"value": "58"}},
        "12": {"Id": "12", "SyncToken": "0", "DocNumber": "1002", "TotalAmt": Decimal("80.00"), "Balance": Decimal("0"), "CustomerRef": {"value": "59"}},
        "13": {"Id": "13", "SyncToken": "0", "DocNumber": "1003", "TotalAmt": Decimal("180.00"), "Balance": Decimal("0"), "CustomerRef": {"value": "60"}}}


def _seed_invoices(fake, n):
    fake.entities["Invoice"] = {str(i): {"Id": str(i), "SyncToken": "0", "TotalAmt": Decimal("120.00"), "Balance": Decimal("0"),
                                         "CustomerRef": {"value": "58"}, "DocNumber": str(1000 + i)} for i in range(1, n + 1)}


# ── contract + registry ──────────────────────────────────────────────────────────────────────────────────
def test_satisfies_contract_and_capabilities_are_known():
    p, *_ = make()
    assert isinstance(p, IntegrationProvider)
    assert all(is_known_capability(c) for c in p.describe_capabilities())
    assert "accounting.journal.create" in p.describe_capabilities()


# ── OAuth token manager: rotation ───────────────────────────────────────────────────────────────────────
def test_first_call_bootstraps_from_env_then_persists_the_rotated_refresh_token():
    p, fake, store, _ = make()
    p.health()
    assert fake.refresh_count == 1
    rec = store.load()
    assert rec["refresh_token"] == "FIXTURE-REFRESH-TOKEN-1"           # the NEW token, not the env one
    assert rec["access_token"] == "FIXTURE-ACCESS-TOKEN-1"


def test_second_refresh_uses_the_persisted_rotated_token_so_stale_env_token_is_never_reused():
    p, fake, store, clock = make()
    p.health()
    clock.t += 7200                                                   # access token expired
    p.health()
    assert fake.refresh_count == 2                                    # fake would answer invalid_grant for the env token
    assert store.load()["refresh_token"] == "FIXTURE-REFRESH-TOKEN-2"
    assert p.health().auth_ok


def test_valid_access_token_is_reused_without_a_refresh():
    p, fake, _, _ = make()
    p.health(); p.health(); p.health()
    assert fake.refresh_count == 1


def test_refresh_token_not_persisted_means_loud_failure_then_recovery_without_a_second_refresh():
    store = qc.MemoryTokenStore(fail_saves=1)
    p, fake, _, _ = make(store=store)
    with pytest.raises(IntegrationError) as e:
        p.read_object("account", "1")
    assert "could not be persisted" in e.value.detail
    assert fake.refresh_count == 1
    assert p.health().healthy                                         # flushes the pending record, no new refresh
    assert fake.refresh_count == 1 and store.load()["refresh_token"] == "FIXTURE-REFRESH-TOKEN-1"


def test_using_a_rotated_out_refresh_token_is_auth_revoked_not_retried_forever():
    store = qc.MemoryTokenStore({"refresh_token": "FIXTURE-REFRESH-TOKEN-OLD"})
    p, fake, _, _ = make(store=store)
    h = p.health()
    assert not h.auth_ok and fake.refresh_count == 0 and len([c for c in fake.calls if "oauth" in c[1]]) == 1


def test_401_on_a_token_that_looked_valid_forces_exactly_one_refresh():
    p, fake, _, _ = make()
    p.health()
    fake.valid_access.clear()                                         # server revoked it early
    assert p.health().healthy and fake.refresh_count == 2


def test_file_token_store_is_owner_only_atomic_and_roundtrips(tmp_path):
    path = tmp_path / "sub" / "qbo.json"
    st = qc.FileTokenStore(str(path))
    assert st.load() is None
    st.save({"refresh_token": "R1", "access_token": "A1", "expires_at": 1.0})
    st.save({"refresh_token": "R2", "access_token": "A2", "expires_at": 2.0})
    assert st.load()["refresh_token"] == "R2"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["qbo.json"]      # no temp files left behind


def test_token_endpoint_request_shape_basic_auth_form_body_https():
    p, fake, _, _ = make()
    p.health()
    url, headers, body = [(c[1], c[2], c[3]) for c in fake.calls if "oauth" in c[1]][0]
    assert url == qc.TOKEN_URL and url.startswith("https://")
    assert headers["Authorization"].startswith("Basic ") and headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert dict(urllib.parse.parse_qsl(body.decode())) == {"grant_type": "refresh_token", "refresh_token": "FIXTURE-REFRESH-TOKEN-0"}
    assert b"FIXTURE-CLIENT-SECRET" not in body                       # client secret travels in the Basic header only


# ── request shape ───────────────────────────────────────────────────────────────────────────────────────
def test_query_request_shape_sandbox_realm_minorversion_bearer():
    p, fake, _, _ = make()
    _seed_invoices(fake, 1)
    p.read_object("invoice", "id:1")
    method, url, headers, body = [c for c in fake.calls if "/query" in c[1]][0]
    sp = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(sp.query))
    assert method == "GET" and body is None
    assert f"{sp.scheme}://{sp.netloc}" == "https://sandbox-quickbooks.api.intuit.com"
    assert sp.path == f"/v3/company/{fake.realm}/query" and q["minorversion"] == "75"
    assert q["query"] == "select * from Invoice where Id = '1' startposition 1 maxresults 1"
    assert headers["Authorization"].startswith("Bearer ") and headers["Accept"] == "application/json"


def test_production_environment_uses_production_host_and_bad_environment_is_refused():
    fake = FakeQuickBooks(environment="production")
    p, *_ = make(fake)
    _seed_invoices(fake, 1)
    p.read_object("invoice", "id:1")
    assert [c[1] for c in fake.calls if "/query" in c[1]][0].startswith("https://quickbooks.api.intuit.com/v3/company/")
    with pytest.raises(IntegrationError):
        make(FakeQuickBooks(), QUICKBOOKS_ENVIRONMENT="staging")
    with pytest.raises(IntegrationError):
        make(FakeQuickBooks(), QUICKBOOKS_REALM_ID="abc/../x")


def test_environment_defaults_to_sandbox():
    fake = FakeQuickBooks()
    e = _env(fake)
    del e["QUICKBOOKS_ENVIRONMENT"]
    assert QuickBooksIntegrationProvider.from_env(accounts=ACC, store=qc.MemoryTokenStore(), request=fake, env=e)._c.environment == "sandbox"


def test_search_follows_startposition_pagination_across_pages():
    p, fake, _, _ = make()
    _seed_invoices(fake, 250)
    out = p.search_objects("invoice", {})
    assert len(out) == 250 and out[0].normalized_fields["amount"] == 12000
    pos = [urllib.parse.parse_qs(urllib.parse.urlsplit(c[1]).query)["query"][0].split("startposition ")[1].split()[0]
           for c in fake.calls if "/query" in c[1]]
    assert pos == ["1", "101", "201"]


def test_page_cap_refuses_instead_of_truncating():
    p, fake, _, _ = make()
    _seed_invoices(fake, 250)
    with pytest.raises(qc.QboError):
        p._c.query("Invoice", all_pages=True, max_results=100, max_pages=2)


@pytest.mark.parametrize("object_type", ["invoice", "payment", "deposit", "account", "journal_entry", "credit_memo",
                                         "refund_receipt", "customer"])
def test_every_required_read_entity_is_queryable(object_type):
    p, fake, _, _ = make()
    entity = qc.READ_ENTITIES[object_type]
    fake.entities[entity] = {"7": {"Id": "7", "SyncToken": "0", "TxnDate": "2026-12-01", "TotalAmt": Decimal("10.50"),
                                   "Line": [], "DisplayName": "x", "Name": "x", "AccountType": "Bank"}}
    ref = "id:" if object_type == "invoice" else ""          # an invoice is addressed by DocNumber unless prefixed
    obs = p.read_object(object_type, ref + "7")
    assert obs is not None and obs.normalized_fields["id"] == "7"
    assert p.read_object(object_type, ref + "8") is None


def test_unsupported_object_and_non_numeric_ids_are_refused_before_any_request():
    p, fake, _, _ = make()
    with pytest.raises(IntegrationError):
        p.read_object("vendor", "1")
    with pytest.raises(IntegrationError):
        p.read_object("invoice", "id:1' or Id != '")
    assert fake.calls == []


def test_query_values_are_escaped_and_field_names_validated():
    q = qc.build_query("Invoice", {"DocNumber": "a' or Id != '1"})
    assert q.startswith("select * from Invoice where DocNumber = 'a\\' or Id != \\'1'")
    for bad in ({"Id; drop": "1"}, {"Id": ("~~", "1")}):
        with pytest.raises(qc.QboError):
            qc.build_query("Invoice", bad)
    with pytest.raises(qc.QboError):
        qc.build_query("Vendor", {})
    with pytest.raises(qc.QboError):
        qc.build_query("Invoice", {"Id": "1\n2"})


def test_normalisation_from_recorded_style_fixtures():
    inv = qc.normalise_entity("Invoice", load("quickbooks", "invoice_query.fixture.json")["QueryResponse"]["Invoice"][0])
    assert inv["amount"] == 12000 and inv["balance"] == 0 and inv["currency"] == "usd" and inv["customer"] == "58"
    je = qc.normalise_journal_entry(load("quickbooks", "journalentry_query.fixture.json")["QueryResponse"]["JournalEntry"][0],
                                    accounts=ACC)
    assert (je["id"], je["payout"], je["amount"], je["balanced"]) == ("142", "po_FX0001", 14808, True)
    assert je["total_debit"] == je["total_credit"] == 38000
    assert je["open_items"] == [{"kind": "dispute_hold", "amount": 18000, "invoice_ref": "1003", "source_id": "txn_FX0005",
                                 "status": "open"}]
    assert "_note" not in inv


# ── exact money ─────────────────────────────────────────────────────────────────────────────────────────
def test_money_is_exact_and_never_rounded():
    assert qc.dec_to_minor(qc.to_decimal(9240.7)) == 924070 and qc.dec_to_minor(qc.to_decimal(Decimal("0.10")) + qc.to_decimal(Decimal("0.20"))) == 30
    assert qc.dec_to_minor(qc.to_decimal(329.3)) == 32930
    for bad in (Decimal("1.005"), 1.005):
        with pytest.raises(qc.QboError):
            qc.dec_to_minor(qc.to_decimal(bad))
    for bad in (True, "x", None, float("nan")):
        with pytest.raises(qc.QboError):
            qc.to_decimal(bad)
    assert qc.dumps_exact({"a": Decimal("9240.70"), "b": [Decimal("0.05")]}) == b'{"a":9240.70,"b":[0.05]}'
    assert qc.loads_exact('{"a": 9240.70}')["a"] == Decimal("9240.70")


# ── the clearing journal entry ──────────────────────────────────────────────────────────────────────────
def _lines_of(body):
    return [(l["JournalEntryLineDetail"]["PostingType"], l["JournalEntryLineDetail"]["AccountRef"]["value"], l["Amount"])
            for l in body["Line"]]


def test_clearing_entry_is_balanced_and_the_dispute_is_an_open_asset_not_a_write_off():
    body = qc.build_clearing_entry(_plan(), ACC, {"1001": "58", "1003": "60"})
    lines = _lines_of(body)
    assert sorted(lines) == sorted([
        ("Debit", "35", Decimal("148.08")), ("Debit", "80", Decimal("3.78")), ("Debit", "80", Decimal("2.62")),
        ("Debit", "80", Decimal("5.52")), ("Debit", "80", Decimal("15.00")), ("Debit", "81", Decimal("25.00")),
        ("Debit", "82", Decimal("180.00")), ("Credit", "36", Decimal("380.00"))])
    assert sum(a for p, _, a in lines if p == "Debit") == sum(a for p, _, a in lines if p == "Credit") == Decimal("380.00")
    dispute = [l for l in body["Line"] if l["JournalEntryLineDetail"]["AccountRef"]["value"] == "82"][0]
    assert dispute["JournalEntryLineDetail"]["Entity"] == {"Type": "Customer", "EntityRef": {"value": "60"}}
    assert "[inv=1003 src=txn_FX0005]" in dispute["Description"]
    assert "dispute hold 180.00 held as an asset, not written off" in body["PrivateNote"]
    assert not [a for p, acct, a in lines if acct in ("80", "81") and a == Decimal("180.00")]   # never expense/revenue
    assert len(body["DocNumber"]) <= 21 and body["PrivateNote"].startswith("redevops:payout=po_FX0001;")


def test_policy_matches_the_accounting_contract_line_for_line():
    from agentic_os.integration import accounting_contract as ac
    f = _fields()
    plan, want = qc.plan_from_fields(f, home_currency="usd"), ac.build_clearing_entry(f)
    assert sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in plan.lines) == \
        sorted((l.role, l.side, l.amount, l.invoice_ref, l.source_id) for l in want.lines)


def test_no_refund_means_no_refund_line_and_no_zero_amount_lines():
    comps = [c for c in _components() if c["type"] != "refund"]
    plan = qc.plan_from_fields(_fields(components=comps, net=17308), home_currency="usd")
    assert all(l.amount > 0 for l in plan.lines) and not [l for l in plan.lines if l.role == "refund_settlement"]


def test_adjustment_goes_to_suspense_in_either_direction():
    comps = _components() + [{"id": "a1", "type": "adjustment", "amount": -150, "invoice_ref": ""},
                              {"id": "a2", "type": "adjustment", "amount": 40, "invoice_ref": ""}]
    plan = qc.plan_from_fields(_fields(components=comps, net=14808 - 150 + 40), home_currency="usd")
    adj = [(l.side, l.amount) for l in plan.lines if l.role == "adjustment"]
    assert sorted(adj) == [("credit", 40), ("debit", 150)]
    with pytest.raises(qc.QboError, match="no account"):                 # without a suspense account it refuses
        qc.build_clearing_entry(plan, qc.Accounts("35", "36", "80", "81", "82"), {"1001": "58", "1003": "60"})


def test_plan_refuses_what_must_not_be_auto_posted():
    assert qc.plan_from_fields(_fields(), home_currency="usd")
    with pytest.raises(qc.QboError, match="balance"):
        qc.plan_from_fields(_fields(net=14807), home_currency="usd")
    with pytest.raises(qc.QboError, match="home currency"):
        qc.plan_from_fields({**_fields(), "currency": "eur"}, home_currency="usd")
    with pytest.raises(qc.QboError, match="names no invoice"):
        qc.plan_from_fields(_fields(components=_components(refund_ref="")), home_currency="usd")
    with pytest.raises(qc.QboError, match="unknown component"):
        qc.plan_from_fields(_fields(components=_components() + [{"id": "x", "type": "mystery", "amount": 1}]), home_currency="usd")
    with pytest.raises(qc.QboError, match="integer"):
        qc.plan_from_fields(_fields(components=[{"id": "x", "type": "charge", "amount": 1.5}]), home_currency="usd")
    with pytest.raises(qc.QboError):
        qc.plan_from_fields(_fields(payout="po bad;"), home_currency="usd")
    with pytest.raises(qc.QboError, match="characters"):
        qc.plan_from_fields(_fields(components=_components(refund_ref="1001] [inv=EVIL")), home_currency="usd")


def test_accounts_must_be_distinct_numeric_ids():
    with pytest.raises(qc.QboError):
        qc.Accounts("35", "35", "80", "81", "82")
    with pytest.raises(qc.QboError):
        qc.Accounts("x", "36", "80", "81", "82")
    assert ACC.role_of("82") == "dispute_hold" and ACC.role_of("999") == "other"


def test_an_invoice_that_does_not_exist_refuses_the_write():
    p, fake = _write_ok()
    fake.entities["Invoice"].pop("11")
    with pytest.raises(IntegrationError) as e:
        p.create_object("journal_entry", _fields())
    assert e.value.code is IntegrationErrorCode.VALIDATION_FAILED and "1001" in e.value.detail and fake.posts == []


# ── approval gate ───────────────────────────────────────────────────────────────────────────────────────
def test_write_without_approval_is_refused_and_posts_nothing():
    p, fake, _, _ = make()
    _seed_fixture_invoices(fake)
    with pytest.raises(IntegrationError) as e:
        p.create_object("journal_entry", _fields(), idempotency_key="po_FX0001")
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED and "approval required" in e.value.detail
    assert fake.posts == [] and not [c for c in fake.calls if c[0] == "POST" and "oauth" not in c[1]]


def test_approval_is_bound_to_the_exact_lines():
    p, fake, *_ = make(approval=approve_fingerprints(_plan().fingerprint()))
    _seed_fixture_invoices(fake)
    assert p.create_object("journal_entry", _fields()).ok
    with pytest.raises(IntegrationError) as e:
        p.create_object("journal_entry", _fields(payout="po_FX0003"))                      # same lines, other payout
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED
    moved = _components()
    moved[7] = {**moved[7], "amount": 17000}
    moved[1] = {**moved[1], "amount": 9000}                                                # different split, same net
    with pytest.raises(IntegrationError):
        p.create_object("journal_entry", _fields(components=moved))
    assert len(fake.posts) == 1


def test_only_a_clearing_entry_can_be_written_no_update_delete_or_other_object():
    p, fake, *_ = make(approval=approve_fingerprints(_plan().fingerprint()))
    for r in (p.update_object("journal_entry", "1", {}), p.create_object("invoice", {}), p.create_object("account", {}),
              p.execute_action("billing.refund.execute", {})):
        assert not r.ok
    assert fake.posts == []


# ── idempotency / read-back ─────────────────────────────────────────────────────────────────────────────
def _write_ok(**kw):
    p, fake, store, clock = make(approval=approve_fingerprints(_plan().fingerprint()), **kw)
    _seed_fixture_invoices(fake)
    p._store = store
    return p, fake


def test_write_carries_requestid_minorversion_and_exact_decimal_body():
    p, fake = _write_ok()
    r = p.create_object("journal_entry", _fields(), idempotency_key="po_FX0001")
    assert r.ok and r.fields["created"] is True and r.fields["amount"] == 14808 and r.fields["balanced"] is True
    method, url, headers, body = [c for c in fake.calls if c[0] == "POST" and "/journalentry" in c[1]][0]
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert q["requestid"] == "rd-je-" + _plan().fingerprint() and q["minorversion"] == "75"
    assert headers["Content-Type"] == "application/json"
    assert b'"Amount":148.08' in body and b'"Amount":380.00' in body and b'"Amount":3.78' in body


def test_rerun_finds_its_own_entry_and_does_not_duplicate():
    p, fake = _write_ok()
    a = p.create_object("journal_entry", _fields())
    b = p.create_object("journal_entry", _fields())
    assert a.ok and b.ok and a.external_id == b.external_id
    assert a.fields["created"] is True and b.fields["created"] is False
    assert len(fake.entities["JournalEntry"]) == 1 and len(fake.posts) == 1


def test_a_second_process_with_empty_cache_still_does_not_duplicate():
    p1, fake = _write_ok()
    p1.create_object("journal_entry", _fields())
    p2, *_ = make(fake, store=p1._store, approval=approve_fingerprints(_plan().fingerprint()))
    assert p2.create_object("journal_entry", _fields()).ok and len(fake.entities["JournalEntry"]) == 1


def test_same_docnumber_with_different_content_is_a_conflict_never_overwritten():
    p, fake = _write_ok()
    p.create_object("journal_entry", _fields())
    je = next(iter(fake.entities["JournalEntry"].values()))
    je["Line"][0]["Amount"] = Decimal("148.09")                     # someone edited it in QBO
    with pytest.raises(IntegrationError) as e:
        p.create_object("journal_entry", _fields())
    assert e.value.code is IntegrationErrorCode.CONFLICT and len(fake.posts) == 1


def test_timeout_after_the_server_committed_is_retried_with_the_same_requestid_and_creates_once():
    p, fake = _write_ok()
    fake.timeout_after_commit = 1
    r = p.create_object("journal_entry", _fields())
    assert r.ok and len(fake.entities["JournalEntry"]) == 1 and len(fake.posts) == 1


def test_unknown_outcome_with_no_retry_left_is_resolved_by_lookup_not_a_second_post():
    p, fake = _write_ok()
    p._c._retries = 0
    fake.timeout_after_commit = 1
    r = p.create_object("journal_entry", _fields())
    assert r.ok and r.fields["created"] is False and len(fake.entities["JournalEntry"]) == 1 and len(fake.posts) == 1


def test_requestid_replays_the_original_answer_when_the_lookup_misses():
    fake = FakeQuickBooks()
    p, *_ = make(fake)
    p.health()
    tok = next(iter(fake.valid_access))
    body = qc.dumps_exact(qc.build_clearing_entry(_plan(), ACC, {"1001": "58", "1003": "60"}))
    url = f"{qc.API_HOSTS['sandbox']}/v3/company/{fake.realm}/journalentry?requestid=same&minorversion=75"
    h = {"Authorization": f"Bearer {tok}"}
    s1, r1 = fake(("POST"), url, h, body)
    s2, r2 = fake(("POST"), url, h, body)
    assert s1 == s2 == 200 and r1 == r2 and len(fake.entities["JournalEntry"]) == 1


def test_silent_write_failure_is_caught_by_the_independent_read_back():
    p, fake = _write_ok()
    fake.drop_writes = True                                          # 200 but nothing stored
    with pytest.raises(IntegrationError) as e:
        p.create_object("journal_entry", _fields())
    assert e.value.code is IntegrationErrorCode.CONFLICT and "cannot be read back" in e.value.detail


def test_write_after_transient_500_is_retried_with_the_same_requestid():
    p, fake = _write_ok()
    p.health()
    fake.script = [200, 200, 200, 500]                               # lookup, invoices ok; first POST 500
    assert p.create_object("journal_entry", _fields()).ok
    posts = [c for c in fake.calls if c[0] == "POST" and "/journalentry" in c[1]]
    ids = {dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(c[1]).query))["requestid"] for c in posts}
    assert len(ids) == 1 and len(fake.entities["JournalEntry"]) == 1


def test_provider_error_maps_to_the_normalised_taxonomy():
    p, fake, *_ = make()
    p.health()
    fake.script = [403]
    with pytest.raises(IntegrationError) as e:
        p.read_object("invoice", "1")
    assert e.value.code is IntegrationErrorCode.PERMISSION_DENIED
    fake.script = [429] * 10
    with pytest.raises(IntegrationError) as e:
        p.read_object("invoice", "1")
    assert e.value.code is IntegrationErrorCode.RATE_LIMITED


def test_fault_text_is_untrusted_and_bounded():
    big = {"Fault": {"Error": [{"Message": "x" * 5000 + "\x1b[31m", "Detail": "d", "code": "1"}]}}
    assert len(qc._fault(big)) <= 300 and "\x1b" not in qc._fault(big)
    assert qc._fault({"unexpected": 1}) == ""


# ── credentials never leak ──────────────────────────────────────────────────────────────────────────────
def test_no_credential_appears_in_any_result_error_or_observation():
    blobs = []
    store = qc.MemoryTokenStore(fail_saves=1)
    p, fake, _, _ = make(store=store, approval=approve_fingerprints(_plan().fingerprint()))
    _seed_fixture_invoices(fake)
    for _ in range(2):
        try:
            blobs.append(repr(p.read_object("invoice", "1001")))
        except IntegrationError as e:
            blobs.append(repr(e) + str(e) + e.detail)
    blobs.append(repr(p.create_object("journal_entry", _fields())))
    blobs.append(repr(p.create_object("journal_entry", _fields())))                      # second: rerun result
    try:
        p.create_object("journal_entry", _fields(net=1))
    except IntegrationError as e:
        blobs.append(repr(e) + e.detail)
    blobs.append(repr(p.health()))
    blobs.append(repr(p.read_object("journal_entry", "je_po_FX0001")))
    bad, *_ = make(store=qc.MemoryTokenStore({"refresh_token": "FIXTURE-REFRESH-TOKEN-OLD"}))
    blobs.append(repr(bad.health()))
    text = "\n".join(blobs)
    for s in SECRETS + ("FIXTURE-REFRESH-TOKEN-OLD",):
        assert s not in text, f"{s} leaked"


def test_scrub_removes_known_secrets_from_provider_text():
    p, fake, *_ = make()
    p.health()
    tok = p._c._tokens._store.load()["access_token"]
    orig = fake.__call__

    def echo(method, url, headers, body):
        if "/query" in url:
            return 400, {"Fault": {"Error": [{"Message": f"bad token {tok}", "code": "1"}]}}
        return orig(method, url, headers, body)
    p._c._req = echo
    with pytest.raises(IntegrationError) as e:
        p.read_object("invoice", "1")
    assert tok not in e.value.detail and "«redacted»" in e.value.detail


# ── plugging into the payout engine ─────────────────────────────────────────────────────────────────────
def _deck():
    """The deck-shaped payout (81 charges; see tests/_stripe_qbo_fakes.deck_shaped_payout) through the Stripe provider."""
    payout, txns = deck_shaped_payout()
    stripe = StripePayoutsProvider("rk_test_FIXTURE_KEY_0001-DO-NOT-STORE", request=FakeStripe(
        payouts={payout["id"]: payout}, txns_by_payout={payout["id"]: txns}, key="rk_test_FIXTURE_KEY_0001-DO-NOT-STORE", page_size=30),
        sleep=lambda s: None)
    bank = InMemoryIntegrationProvider("bank", capabilities=("object.read",))
    bank.create_object("deposit", {"id": "d1", "amount": payout["amount"], "currency": "usd", "payout_ref": payout["id"]})
    return payout, stripe, bank


def test_stripe_lines_carry_no_invoice_link_so_the_contract_refuses_the_refund_and_nothing_is_posted():
    """Stripe's balance transaction names no QuickBooks invoice. Something upstream (a charge->invoice mapping) must
    supply invoice_ref before a refund can be settled; until then the entry is refused, not guessed."""
    payout, stripe, bank = _deck()
    qbo, fake, *_ = make(approval=lambda a, fp: True)
    out = run_payout_reconciliation(stripe, bank, qbo, payout["id"])
    assert out.reconciliation.reconciled and not out.ok and out.discharge.exception.category.name == "ACTION_FAILED"
    assert fake.posts == []


def test_engine_without_approval_is_an_action_failed_exception_and_nothing_is_posted():
    from agentic_os.integration.accounting_fixture import sample_scenario
    from agentic_os.integration.testkit import seed_providers
    from agentic_os.integration.providers.quickbooks_fake import parity_accounts, parity_store_views
    sc = sample_scenario()
    qbo, fake, *_ = make(approval=deny_all)
    parity_store_views(fake, parity_accounts())["seed"](sc)
    stripe, _b, _a = seed_providers(sc.payout)
    out = run_payout_reconciliation(stripe, qbo, qbo, sc.payout_id)
    assert out.reconciliation.reconciled and not out.ok and out.discharge.exception.category.name == "ACTION_FAILED"
    assert fake.posts == []


def test_engine_variance_never_reaches_quickbooks():
    payout, stripe, _ = _deck()
    bank = InMemoryIntegrationProvider("bank", capabilities=("object.read",))
    bank.create_object("deposit", {"id": "d1", "amount": payout["amount"] - 137, "currency": "usd", "payout_ref": payout["id"]})
    qbo, fake, *_ = make(approval=lambda a, fp: True)
    out = run_payout_reconciliation(stripe, bank, qbo, payout["id"])
    assert not out.reconciliation.reconciled and out.exception and fake.posts == []
    assert not [c for c in fake.calls if "/query" in c[1] or "/journalentry" in c[1]]


def test_contract_shaped_reads_invoice_payment_deposit_credit_memo_netting():
    from agentic_os.integration.accounting_fixture import sample_scenario
    from agentic_os.integration.providers.quickbooks_fake import parity_accounts, parity_store_views
    sc = sample_scenario()
    qbo, fake, *_ = make()
    parity_store_views(fake, parity_accounts())["seed"](sc)
    inv = qbo.read_object("invoice", "SYN-INV-B").normalized_fields
    assert (inv["amount"], inv["balance"], inv["credit_held"], inv["outstanding"], inv["status"]) == (355000, 0, 25000, -25000, "Credit")
    assert qbo.read_object("invoice", "id:12").normalized_fields["id"] == "SYN-INV-B"
    assert qbo.read_object("invoice", "SYN-INV-NOPE") is None
    assert [p.normalized_fields["amount"] for p in qbo.search_objects("payment", {"invoice_ref": "SYN-INV-B"})] == [355000]
    assert [d.normalized_fields["amount"] for d in qbo.search_objects("deposit", {"payout_ref": sc.payout_id})] == [924070]
    assert qbo.search_objects("deposit", {"payout_ref": "po_other"}) == []


# ── the shared core is byte-identical to the connectors repo's copy ─────────────────────────────────────────
def test_core_file_is_pinned():
    digest = hashlib.sha256(Path(qc.__file__).read_bytes()).hexdigest()
    pin = Path(__file__).with_name("fixtures") / "stripe_qbo" / "CORE_SHA256"
    pins = {name: sha for sha, name in (line.split() for line in pin.read_text().splitlines() if line.strip())}
    assert pins["quickbooks_core.py"] == digest, "quickbooks_core.py changed: update the copy in redevops-connectors and the pin"


# ── data-use: provider data is never persisted (it must not be able to reach a learning dataset) ────────────
def test_provider_data_is_never_written_to_disk_only_the_token_record(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = qc.FileTokenStore(str(tmp_path / "tok" / "qbo.json"))
    p, fake, *_ = make(store=store, approval=approve_fingerprints(_plan().fingerprint()))
    _seed_fixture_invoices(fake)
    fake.entities["Customer"] = {"58": {"Id": "58", "DisplayName": "x"}}
    p.search_objects("customer", {})
    assert p.create_object("journal_entry", _fields()).ok
    p.read_object("journal_entry", "je_po_FX0001")
    files = sorted(str(f.relative_to(tmp_path)) for f in tmp_path.rglob("*") if f.is_file())
    assert files == ["tok/qbo.json"]
    assert set(json.loads((tmp_path / "tok" / "qbo.json").read_text())) <= {"access_token", "refresh_token", "expires_at",
                                                                         "refresh_expires_at", "realm_id"}


def test_engine_end_to_end_with_an_invoice_link_posts_one_balanced_entry_and_leaves_the_dispute_open():
    """Deck-shaped payout (81 charges) through the Stripe provider, the invoice link supplied by the caller, into QBO."""
    payout, txns = deck_shaped_payout()
    refs = {f"ch_DK{n:04d}": f"INV-{n:04d}" for n in range(1, 82)}
    refs.update({"re_DK0001": "INV-0081", "du_DK0001": "INV-0080"})            # the $400 charge was refunded; the $180 disputed
    stripe = StripePayoutsProvider("rk_test_FIXTURE_KEY_0001-DO-NOT-STORE", sleep=lambda s: None, invoice_refs=refs, request=FakeStripe(
        payouts={payout["id"]: payout}, txns_by_payout={payout["id"]: txns}, key="rk_test_FIXTURE_KEY_0001-DO-NOT-STORE", page_size=30))
    bank = InMemoryIntegrationProvider("bank", capabilities=("object.read",))
    bank.create_object("deposit", {"id": "d1", "amount": payout["amount"], "currency": "usd", "payout_ref": payout["id"]})
    qbo, fake, *_ = make(approval=lambda action, fp: True)
    fake.entities["Invoice"] = {str(100 + n): {"Id": str(100 + n), "SyncToken": "0", "DocNumber": f"INV-{n:04d}", "TotalAmt": Decimal("1"),
                                               "Balance": Decimal("0"), "CustomerRef": {"value": str(500 + n)}} for n in range(1, 82)}
    out = run_payout_reconciliation(stripe, bank, qbo, payout["id"])
    assert out.reconciliation.reconciled and out.ok, getattr(out, "exception", None)
    assert len(fake.posts) == 1
    lines = [(l["JournalEntryLineDetail"]["PostingType"], l["JournalEntryLineDetail"]["AccountRef"]["value"], l["Amount"])
             for l in fake.posts[0]["Line"]]
    assert ("Debit", "35", Decimal("9240.70")) in lines and ("Credit", "36", Decimal("10000.00")) in lines
    assert ("Debit", "82", Decimal("180.00")) in lines and ("Debit", "81", Decimal("250.00")) in lines
    assert sum(a for p, acct, a in lines if acct == "80") == Decimal("329.30")
    assert not [1 for p, acct, a in lines if acct not in ("35", "36", "80", "81", "82")]      # nothing written off
