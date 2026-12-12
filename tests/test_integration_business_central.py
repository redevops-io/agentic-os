"""Business Central provider: offline tests against the SYNTHETIC fake (business_central_fake). Passing these is fixture
verification only; it says nothing about a live Business Central environment. The shared accounting-parity suite
(tests/test_payout_reconciliation_parity.py) runs the same provider through the contract."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from agentic_os.integration import accounting_contract as ac
from agentic_os.integration.accounting_fixture import PAYOUT_ID, sample_scenario
from agentic_os.integration.provider import IntegrationError, IntegrationErrorCode
from agentic_os.integration.providers import business_central as bc
from agentic_os.integration.providers import business_central_core as core
from agentic_os.integration.providers.business_central_fake import (
    FakeBusinessCentral, parity_accounts, parity_store_views)

CLOCK = lambda: 1_800_000_000.0                                                       # noqa: E731


def build(fake=None, *, approval=lambda a, fp: True, sign=1, route="journals", custom=True, same_identity=False):
    fake = fake or FakeBusinessCentral()
    cfg = core.BcConfig(fake.api_root, fake.company_id, "fixture")

    def mk(cid, secret):
        return core.BcClient(auth=core.ClientCredentialsAuth(tenant_id=fake.tenant, client_id=cid, secret=lambda: secret, post_form=fake.token, clock=CLOCK),
                             request=fake, config=cfg, sleep=lambda s: None)
    w = mk(fake.writer_id, fake.writer_secret)
    r = w if same_identity else mk(fake.reader_id, fake.reader_secret)
    acct = parity_accounts()
    prov = bc.BusinessCentralIntegrationProvider(
        writer=w, reader=r, accounts=acct, journal=core.JournalTarget(fake.journal_batch_id),
        payment=core.PaymentTarget(fake.payment_batch_id, route, sign, custom), approval=approval, posting_date="2026-03-12", custom_api=custom)
    views = parity_store_views(fake, acct)
    return fake, prov, views


def seeded(**kw):
    fake, prov, views = build(**kw)
    sc = sample_scenario()
    views["seed"](sc)
    return fake, prov, views, sc


def payout_fields(sc):
    comps = [{"id": t.id, "type": t.type, "amount": t.amount, "invoice_ref": t.invoice_ref} for t in sc.payout.txns]
    return {"id": f"je_{sc.payout_id}", "payout": sc.payout_id, "currency": "usd", "amount": sc.payout.net_amount, "components": comps}


# ── identities and configuration ────────────────────────────────────────────────────────────────────────
def test_reader_and_writer_must_be_different_identities():
    with pytest.raises(IntegrationError) as e:
        build(same_identity=True)
    assert e.value.code == IntegrationErrorCode.PERMISSION_DENIED and "different identities" in e.value.detail


def test_production_environment_is_refused_unless_explicit():
    with pytest.raises(core.BcError, match="production"):
        core.saas_api_root("contoso.onmicrosoft.com", "Production")
    assert core.saas_api_root("contoso.onmicrosoft.com", "Sandbox").endswith("/Sandbox")
    assert core.saas_api_root("contoso.onmicrosoft.com", "production", allow_production=True).endswith("/production")


def test_basic_auth_is_refused_against_the_saas_host_and_allowed_for_a_container():
    fake = FakeBusinessCentral()
    cfg = core.BcConfig(fake.api_root, fake.company_id)
    with pytest.raises(core.BcError, match="not supported on Business Central online"):
        core.BcClient(auth=core.BasicAuth(username="svc", access_key=lambda: "k"), request=fake, config=cfg)
    cont = core.BcConfig(core.container_api_root("https://bcsandbox:7048/BC"), fake.company_id)
    core.BcClient(auth=core.BasicAuth(username="svc", access_key=lambda: "k"), request=fake, config=cont)
    with pytest.raises(core.BcError):
        core.container_api_root("http://bcsandbox:7048/BC")
    with pytest.raises(core.BcError, match="SaaS host"):
        core.container_api_root("https://api.businesscentral.dynamics.com/x")


def test_the_read_only_identity_cannot_write_and_a_write_without_approval_is_refused():
    fake, prov, _v, sc = seeded(approval=lambda a, fp: False)
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", payout_fields(sc))
    assert e.value.code == IntegrationErrorCode.PERMISSION_DENIED and "approval required" in e.value.detail
    assert fake.posts == [] and fake.gl == []
    reader = prov._r
    with pytest.raises(core.BcError) as e2:
        reader.post(f"journals({fake.journal_batch_id})/journalLines", {"accountNumber": "60100"})
    assert e2.value.code == "permission_denied"


def test_an_approval_covers_exactly_one_fingerprint():
    fake, _p, _v, sc = seeded()
    plan = core.plan_from_fields(payout_fields(sc), home_currency="usd", posting_date="2026-03-12")
    ap = bc.approve_fingerprints(plan.fingerprint())
    assert ap(bc.ACTION_JOURNAL, plan.fingerprint()) and not ap(bc.ACTION_JOURNAL, "0" * 32) and not ap("accounting.journal.delete", plan.fingerprint())
    moved = core.plan_from_fields(payout_fields(sc), home_currency="usd", posting_date="2026-03-13")
    assert moved.fingerprint() != plan.fingerprint()                  # a different posting date is a different approval


def test_secrets_never_appear_in_urls_errors_or_the_call_log():
    fake, prov, _v, sc = seeded()
    prov.create_object("journal_entry", payout_fields(sc))
    blob = json.dumps([(m, u) for m, u, _h, _b in fake.calls])
    assert fake.writer_secret not in blob and fake.reader_secret not in blob
    fake2 = FakeBusinessCentral()
    bad = core.ClientCredentialsAuth(tenant_id=fake2.tenant, client_id=fake2.writer_id, secret=lambda: "wrong", post_form=fake2.token, clock=CLOCK)
    with pytest.raises(core.BcError) as e:
        bad.headers()
    assert "wrong" not in str(e.value) and e.value.code == "auth_revoked"


# ── pagination, filters, origin pinning ─────────────────────────────────────────────────────────────────
def test_pagination_follows_next_links_and_filters_quote_values():
    fake, prov, _v, sc = seeded()
    prov.create_object("journal_entry", payout_fields(sc))
    assert len(fake.gl) > fake.page_size
    rows = core.gl_entries(prov._r, core.doc_number(core.DOC_PREFIX_CLEARING, PAYOUT_ID))
    assert len(rows) == len(fake.gl)
    assert core.odata_filter(("number", "eq", "O'Brien")) == "number eq 'O''Brien'"
    with pytest.raises(core.BcError):
        core.odata_filter(("number; drop", "eq", "x"))
    with pytest.raises(core.BcError):
        core.odata_filter(("number", "eq", "a\nb"))


def test_a_next_link_to_another_origin_is_never_followed():
    fake, prov, _v, _sc = seeded()
    calls = []

    def evil(method, url, headers, body):
        calls.append(url)
        return 200, {"value": [{"id": "x"}], "@odata.nextLink": "https://evil.example/steal?x=1"}
    c = core.BcClient(auth=prov._r.auth, request=evil, config=prov._r.config, sleep=lambda s: None)
    with pytest.raises(core.BcError, match="another origin"):
        c.get_all("salesInvoices")
    assert all(u.startswith(fake.api_root) for u in calls)


# ── flow 1: the clearing entry ──────────────────────────────────────────────────────────────────────────
def test_clearing_entry_is_posted_once_and_read_back_by_the_reader_identity():
    fake, prov, views, sc = seeded()
    res = prov.create_object("journal_entry", payout_fields(sc))
    assert res.ok and res.fields["created"] is True and res.fields["balanced"] is True and res.fields["amount"] == 924070
    assert res.fields["total_debit"] == res.fields["total_credit"] == 1000000
    assert views["entry_count"](PAYOUT_ID) == 1
    again = prov.create_object("journal_entry", payout_fields(sc))
    assert again.ok and again.fields["created"] is False and views["entry_count"](PAYOUT_ID) == 1
    assert sum(1 for r, _b in fake.posts if r.endswith("/journalLines")) == len(core.plan_from_fields(payout_fields(sc), home_currency="usd", posting_date="2026-03-12").lines)
    tokens = {fake.tokens[h["Authorization"][7:]] for _m, u, h, _b in fake.calls if "Authorization" in h and "generalLedgerEntries" in u}
    assert tokens == {"reader"}                                    # the ledger was only ever read by the read-only identity
    obs = prov.verify_action("journal_entry", f"je_{PAYOUT_ID}")
    assert obs.normalized_fields["posted"] is True and obs.normalized_fields["balanced"] is True


def test_posting_is_refused_when_the_batch_holds_someone_elses_lines():
    fake, prov, views, sc = seeded()
    fake.add_foreign_line()
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", payout_fields(sc))
    assert e.value.code == IntegrationErrorCode.CONFLICT and "batch-wide" in e.value.detail
    assert fake.gl == [] and views["entry_count"](PAYOUT_ID) == 0           # nothing posted, foreign line untouched
    assert len(fake.general_lines) == 1


def test_an_interrupted_run_resumes_with_only_the_missing_lines():
    fake, prov, views, sc = seeded()
    plan = core.plan_from_fields(payout_fields(sc), home_currency="usd", posting_date="2026-03-12")
    first = plan.lines[0]
    fake._post(False, f"journals({fake.journal_batch_id})/journalLines", core.journal_line_body(plan, first, parity_accounts()))   # one line from a crashed run
    res = prov.create_object("journal_entry", payout_fields(sc))
    assert res.ok and views["entry_count"](PAYOUT_ID) == 1
    created = [b for r, b in fake.posts if r.endswith("/journalLines")]
    assert len(created) == len(plan.lines)                                    # one earlier + the rest, never duplicated


def test_a_stray_line_of_our_own_document_that_is_not_in_the_plan_blocks_posting():
    fake, prov, _v, sc = seeded()
    plan = core.plan_from_fields(payout_fields(sc), home_currency="usd", posting_date="2026-03-12")
    fake.add_foreign_line(doc=plan.document_number, amount="1.00")
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", payout_fields(sc))
    assert e.value.code == IntegrationErrorCode.CONFLICT and fake.gl == []


def test_an_acknowledged_post_that_posted_nothing_is_not_reported_as_success():
    fake, prov, _v, sc = seeded()
    fake.drop_writes = True
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", payout_fields(sc))
    assert e.value.code == IntegrationErrorCode.CONFLICT and "no G/L entries" in e.value.detail


def test_an_unknown_post_outcome_is_resolved_by_looking_at_the_ledger():
    fake, prov, views, sc = seeded()
    fake.timeout_after_post = 1                          # the post commits, then the answer is lost
    res = prov.create_object("journal_entry", payout_fields(sc))
    assert res.ok and views["entry_count"](PAYOUT_ID) == 1


def test_an_existing_entry_with_different_content_is_never_overwritten():
    fake, prov, views, sc = seeded()
    prov.create_object("journal_entry", payout_fields(sc))
    changed = payout_fields(sc)
    changed["components"] = [dict(c, amount=c["amount"] + (1 if c["type"] == "fee" else 0)) if c["type"] == "fee" and c["id"].endswith("_A") else c
                             for c in changed["components"]]
    changed["amount"] -= 1
    with pytest.raises(IntegrationError) as e:
        prov.create_object("journal_entry", changed)
    assert e.value.code == IntegrationErrorCode.CONFLICT
    assert views["entry_count"](PAYOUT_ID) == 1


def test_rate_limit_is_retried_and_a_server_error_on_a_write_is_not():
    fake, prov, _v, sc = seeded()
    fake.script = [429, 429]
    assert prov.read_object("invoice", "SYN-INV-A") is not None            # reads retry
    fake.script = []
    seen = []
    orig = fake.__call__

    def flaky(method, url, headers, body):
        if method == "POST" and url.endswith("/journalLines"):
            seen.append(url)
            return 500, {"error": {"message": "boom"}}
        return orig(method, url, headers, body)
    w = core.BcClient(auth=prov._w.auth, request=flaky, config=prov._w.config, sleep=lambda s: None)
    prov2 = bc.BusinessCentralIntegrationProvider(writer=w, reader=prov._r, accounts=parity_accounts(), journal=prov._journal, approval=lambda a, f: True,
                                                  posting_date="2026-03-12", custom_api=True)
    with pytest.raises(IntegrationError) as e:
        prov2.create_object("journal_entry", payout_fields(sc))
    assert e.value.code == IntegrationErrorCode.PROVIDER_UNAVAILABLE and len(seen) == 1     # one attempt: the outcome of a write is unknown


# ── flow 2: payment application ─────────────────────────────────────────────────────────────────────────
def open_invoice(fake, views, number="OPEN-1", amount=250000, customer="C20000"):
    from decimal import Decimal as D
    inv = {"id": "11111111-1111-4111-8111-111111111111", "number": number, "customerNumber": customer, "currencyCode": "",
           "totalAmountIncludingTax": D("2500.00"), "remainingAmount": D("2500.00"), "status": "Open"}
    fake.invoices[inv["id"]] = inv
    fake.cust_ledger.append({"id": "22222222-2222-4222-8222-222222222222", "entryNumber": 900, "customerNumber": customer, "documentType": "Invoice",
                             "documentNumber": number, "externalDocumentNumber": "", "description": "", "postingDate": "2026-03-01",
                             "amount": D("2500.00"), "remainingAmount": D("2500.00"), "open": True, "closedByEntryNo": 0, "appliesToDocNo": ""})
    return inv


PAY = {"id": "pay_test_0001", "invoice_ref": "OPEN-1", "amount": 100000, "currency": "usd"}


def test_a_payment_is_applied_to_one_open_invoice_and_proven_by_the_reader():
    fake, prov, views, _sc = seeded()
    inv = open_invoice(fake, views)
    res = prov.create_object("payment", dict(PAY))
    f = res.fields
    assert res.ok and f["created"] is True and f["amount"] == 100000
    assert (f["invoice_balance_before"], f["invoice_balance_after"], f["invoice_status"]) == (250000, 150000, "Open")
    assert Decimal(inv["remainingAmount"]) == Decimal("1500.00")
    assert f["verified_by"].startswith("entra:") and f["verified_by"] != prov._w.identity
    assert {l["accountNumber"] for l in fake.gl if l["documentNumber"] == f["document_number"]} == {"10100", "11000"}
    # re-run: nothing more is written, same answer
    again = prov.create_object("payment", dict(PAY))
    assert again.ok and again.fields["created"] is False and Decimal(inv["remainingAmount"]) == Decimal("1500.00")
    assert len([e for e in fake.cust_ledger if e["documentType"] == "Payment" and e["documentNumber"] == f["document_number"]]) == 1


def test_the_final_payment_closes_the_invoice_and_search_finds_it_through_the_ledger_link():
    fake, prov, views, _sc = seeded()
    open_invoice(fake, views)
    res = prov.create_object("payment", {**PAY, "amount": 250000})
    assert res.ok and res.fields["invoice_status"] == "Paid" and res.fields["invoice_balance_after"] == 0
    assert prov.read_object("invoice", "OPEN-1").normalized_fields["status"] == "Paid"


def test_overpayment_non_open_unknown_invoice_and_missing_approval_are_refused_without_writing():
    fake, prov, views, _sc = seeded()
    open_invoice(fake, views)
    for fields, code in [({**PAY, "amount": 250001}, IntegrationErrorCode.VALIDATION_FAILED),
                         ({**PAY, "invoice_ref": "SYN-INV-A"}, IntegrationErrorCode.VALIDATION_FAILED),     # already Paid
                         ({**PAY, "invoice_ref": "NOPE"}, IntegrationErrorCode.OBJECT_NOT_FOUND),
                         ({**PAY, "amount": 0}, IntegrationErrorCode.VALIDATION_FAILED),
                         ({**PAY, "currency": "eur"}, IntegrationErrorCode.VALIDATION_FAILED)]:
        with pytest.raises(IntegrationError) as e:
            prov.create_object("payment", fields)
        assert e.value.code == code
    assert fake.payment_lines == [] and fake.gl == []


def test_the_wrong_amount_sign_posts_but_is_caught_by_the_independent_read_back():
    fake, prov, views, _sc = seeded(sign=1)
    fake.payment_sign = -1                               # this "BC" wants the opposite sign (the UNCONFIRMED point)
    inv = open_invoice(fake, views)
    with pytest.raises(IntegrationError) as e:
        prov.create_object("payment", dict(PAY))
    assert e.value.code == IntegrationErrorCode.CONFLICT and "went 250000" in e.value.detail
    # the connector reports the discrepancy; configured with the right sign it succeeds
    fake3, prov3, views3, _s3 = seeded(sign=-1)
    fake3.payment_sign = -1
    open_invoice(fake3, views3)
    assert prov3.create_object("payment", dict(PAY)).ok


def test_a_payment_that_posts_but_is_not_applied_is_a_conflict_not_a_success():
    fake, prov, views, _sc = seeded()
    open_invoice(fake, views)
    fake.apply_wrong = True
    with pytest.raises(IntegrationError) as e:
        prov.create_object("payment", dict(PAY))
    assert e.value.code == IntegrationErrorCode.CONFLICT and "not applied exactly" in e.value.detail


def test_posting_a_payment_batch_through_journals_may_not_exist_and_the_custom_route_is_the_fallback():
    fake, prov, views, _sc = seeded()
    fake.journals_post_covers_payment_batch = False       # the UNCONFIRMED point, the pessimistic answer
    open_invoice(fake, views)
    with pytest.raises(IntegrationError) as e:
        prov.create_object("payment", dict(PAY))
    assert e.value.code == IntegrationErrorCode.OBJECT_NOT_FOUND and fake.gl == []
    assert len(fake.payment_lines) == 1                   # the draft line stays for a human (documented), nothing is posted
    fake2, prov2, views2, _s2 = seeded(route="custom")
    fake2.journals_post_covers_payment_batch = False
    open_invoice(fake2, views2)
    assert prov2.create_object("payment", dict(PAY)).ok


def test_a_foreign_line_in_the_payment_batch_blocks_posting():
    fake, prov, views, _sc = seeded()
    open_invoice(fake, views)
    fake.payment_lines.append({"id": "x", "documentNumber": "SOMEONE", "customerNumber": "C20000", "amount": Decimal("5.00")})
    with pytest.raises(IntegrationError) as e:
        prov.create_object("payment", dict(PAY))
    assert e.value.code == IntegrationErrorCode.CONFLICT and fake.gl == []


def test_payment_amounts_are_exact_and_other_object_types_cannot_be_written():
    assert core.to_minor("1500.10") == 150010 and core.to_minor(Decimal("0.07")) == 7
    with pytest.raises(core.BcError):
        core.to_minor("1.005")
    assert core.dumps_exact({"a": Decimal("1500.10"), "b": -Decimal("0.07")}) == b'{"a":1500.10,"b":-0.07}'
    fake, prov, _v, _sc = seeded()
    r = prov.create_object("invoice", {"number": "X"})
    assert not r.ok and r.error == IntegrationErrorCode.PERMISSION_DENIED
    assert not prov.update_object("invoice", "x", {}).ok


# ── reads that need the custom ledger API say so ────────────────────────────────────────────────────────
def test_deposit_and_payment_reads_need_the_custom_api_and_say_so():
    fake, prov, _v, _sc = seeded(custom=False)
    with pytest.raises(IntegrationError) as e:
        prov.search_objects("deposit", {"payout_ref": PAYOUT_ID})
    assert e.value.code == IntegrationErrorCode.SCHEMA_CHANGED and "redevops ledger extension" in e.value.detail


def test_the_provider_is_registered_but_not_live_verified():
    h = bc.parity_backend()
    assert h.name == "business-central" and h.live_verified is False


# ── the live qualification runner, exercised against the fake ──────────────────────────────────────────
def test_qualification_probe_passes_on_a_correct_setup_and_catches_a_writable_reader(capsys):
    from agentic_os.integration.providers import business_central_qualify as q
    fake, prov, _v, _sc = seeded()
    rep = q.probe(prov)
    assert all(s["status"] == "PASS" for s in rep), rep
    assert any("read-only confirmed" in s["detail"] for s in rep)
    fake.reader_can_write = True
    bad = {s["step"]: s for s in q.probe(prov)}
    assert bad["Q3 reader identity is read-only"]["status"] == "FAIL"
    assert fake.general_lines == []                       # the probe's invalid account created nothing


def test_qualification_write_needs_the_gate_and_the_exact_fingerprint_then_proves_both_flows():
    from agentic_os.integration.providers import business_central_qualify as q
    fake, prov, views, _sc = seeded(approval=lambda a, f: False)
    open_invoice(fake, views)
    plan = q.plan_report(prov, "r1", "OPEN-1", 10000, "2026-03-12")
    assert q.write(prov, "r1", "OPEN-1", 10000, "2026-03-12", {})[0]["status"] == "FAIL" and fake.gl == []          # no sandbox gate
    gated = {"BC_QUALIFY_ALLOW_WRITE": "sandbox"}
    wrong = q.write(prov, "r1", "OPEN-1", 10000, "2026-03-12", {**gated, "BC_QUALIFY_APPROVE_JOURNAL": "0" * 32})
    assert [s["status"] for s in wrong] == ["FAIL", "FAIL"] and fake.gl == []                                        # fingerprint does not match
    ok = q.write(prov, "r1", "OPEN-1", 10000, "2026-03-12", {**gated, "BC_QUALIFY_APPROVE_JOURNAL": plan["journal_fingerprint"],
                                                             "BC_QUALIFY_APPROVE_PAYMENT": plan["payment_fingerprint"]})
    assert [s["status"] for s in ok] == ["PASS", "PASS"], ok
    assert "balanced=True" in ok[0]["detail"] and "invoice 250000->240000" in ok[1]["detail"]


def test_qualification_cli_prints_json_without_secrets(capsys):
    from agentic_os.integration.providers import business_central_qualify as q
    fake, prov, _v, _sc = seeded()
    rc = q.main(["probe"], provider=prov, env={})
    out = capsys.readouterr().out
    assert rc == 0 and fake.writer_secret not in out and fake.reader_secret not in out and json.loads(out)


def test_business_central_is_declared_in_the_data_use_registry_conservatively():
    from agentic_os.integrations.business.data_use_registry import default_registry
    reg = default_registry()
    assert reg.has_provider("business_central") and reg.has_provider("dynamics_365_business_central")
    pol = reg.provider_policy("business_central")
    assert pol.known and pol.legal_review.value == "UNREVIEWED"
    for dim in ("inference_with_external_models", "external_model_provider_disclosure", "runtime_adaptive_learning",
                "model_training_fine_tuning", "cross_customer_learning", "derived_aggregated_data"):
        assert pol.dim(dim).value.value == "UNKNOWN", dim
    assert pol.dim("operational_use").value.value == "RESTRICTED"
