"""Governed writes (app records, Postiz posts, market plans) are not behind ``OutboundBoundary``; this shows they are held to the same properties, and that the provider
clients they use cannot be reached any other way in the production profile.

FIXTURE-TESTED (the writes fakes over an httpx transport). The properties, each a test:

* a request is a proposal until a person of the same tenant approves exactly what they were shown; proposing changes nothing at the provider;
* the approval is bound to the inputs' digest (a wrong digest is refused), is single-use, and is recorded with who and what (the Mission Runtime's ledger);
* the idempotency key is unique per requester: asking again is the same request, never a second write;
* the tenant's kill switch (``GovernedWrites.halted``) is read at the last moment: an approved change of a halted tenant is not performed;
* the provider client acts only inside that performance: in the production profile a direct call to the same writers is refused and nothing reaches the provider.

The other existing tests of the same guarantees (``test_governed_writes.py`` and the per-application files) are listed in ``ELSEWHERE`` of that file.
"""
from __future__ import annotations

import pytest

from agentic_os import dispatch_guard as dg
from agentic_os.dispatch_guard import DirectProviderRefused
from agentic_os.governed_writes.service import WriteError
from tests.test_governed_writes import CASES, World, _changes, _env   # noqa: F401  (the fixtures and the world of the governed-writes tests; _env puts the process in the production profile)


@pytest.fixture(autouse=True)
def _no_ambient_opt_in(monkeypatch):
    monkeypatch.delenv(dg.ENV_OPT_IN, raising=False)
    dg.clear_direct_audit()
    yield
    dg.clear_direct_audit()


@pytest.mark.parametrize("action", sorted(CASES))
def test_an_approved_governed_write_reaches_the_provider_only_inside_its_performance(tmp_path, action):
    w = World(tmp_path)
    r = w.ask(action)
    assert r["state"] == "pending" and _changes(w.apps) == []                       # proposing reached nobody
    assert [x["decision"] for x in dg.direct_audit()] == []
    done = w.approve(r["request_id"])
    assert done["state"] == "executed_verified" and len(_changes(w.apps)) >= 1     # approved and performed, in the production profile, by the guarded clients
    assert [x for x in dg.direct_audit() if x["decision"] != "refused"] == []        # no opt-in was needed or used
    assert [x for x in dg.direct_audit() if x["decision"] == "refused"] == []        # and the performance was not refused by the guard
    # the same clients, called by anything else, are refused and reach nobody
    before = len(_changes(w.apps))
    erp, chatwoot, twenty = w.writes.writers["erpnext"], w.writes.writers["chatwoot"], w.writes.writers["twenty"]
    with pytest.raises(DirectProviderRefused) as e:
        erp.add_comment("Sales Invoice", "SINV-1", "a direct write", "footer")
    assert e.value.code == "no_dispatch_ticket"
    with pytest.raises(DirectProviderRefused):
        chatwoot.add_private_note(7, "a direct note")
    with pytest.raises(DirectProviderRefused):
        twenty.create_company("Directco", "directco.example")
    assert len(_changes(w.apps)) == before
    assert [x["decision"] for x in dg.direct_audit()] == ["refused"] * 3


def test_the_approval_is_bound_to_the_digest_single_use_and_recorded(tmp_path):
    w = World(tmp_path)
    r = w.ask("crm.request_person")
    rid = r["request_id"]
    shown = w.writes.get(rid, tenant="acme", for_approver=True)
    with pytest.raises(WriteError) as bad:
        w.writes.decide(rid, approve=True, digest="0" * 64, approver="approver:acme", tenant="acme")
    assert bad.value.code in ("conflict", "invalid", "denied", "refused")           # not what the person was shown
    assert _changes(w.apps) == []
    done = w.approve(rid)
    assert done["state"] == "executed_verified"
    written = len(_changes(w.apps))
    with pytest.raises(WriteError) as again:
        w.writes.decide(rid, approve=True, digest=shown["digest"], approver="approver:acme", tenant="acme")
    assert again.value.code == "conflict" and len(_changes(w.apps)) == written    # single use
    events = w.writes.runtime.store.for_mission(rid)
    granted = next(e for e in events if e.type == "ApprovalGranted")
    assert granted.payload["approver"] == "approver:acme" and granted.payload["capability"] == "crm.request_person"
    assert shown["inputs"] == CASES["crm.request_person"]                           # the approver saw exactly what would be written


def test_a_governed_write_is_performed_once_and_a_halted_tenant_s_approved_change_is_not_performed(tmp_path):
    w = World(tmp_path)
    halted = {"acme": False}
    w.writes.halted = lambda tenant: halted.get(tenant, False)
    a = w.ask("erp.request_comment", key="key-00000001")
    again = w.ask("erp.request_comment", key="key-00000001")                         # the same key: the same request, not a second
    assert again["request_id"] == a["request_id"] and again.get("replayed") is True
    with pytest.raises(WriteError) as conflict:
        w.ask("erp.request_comment", inputs={**CASES["erp.request_comment"], "text": "other words"}, key="key-00000001")
    assert conflict.value.code == "conflict"                                         # the key names one content
    w.approve(a["request_id"])
    one = len(_changes(w.apps))
    assert one >= 1
    w.ask("erp.request_comment", key="key-00000001")
    assert len(_changes(w.apps)) == one                                              # asking again after it ran performs nothing
    b = w.ask("erp.request_comment", key="key-00000002")
    halted["acme"] = True                                                            # the kill switch, after the approval was asked for
    done = w.approve(b["request_id"])
    assert done["executed"] is False and "kill switch" in (done.get("note") or "") and len(_changes(w.apps)) == one
