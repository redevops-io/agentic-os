"""The generic integration UI routes (``/api/integrations/v1/``, docs/integrations/UI_CONTRACTS.md) in the installed app as it runs: the real local-capability gate
(session header, CSRF header, no agent bearer), the real routes, W1's service behind them and the simulators on loopback. FIXTURE-TESTED: nothing is sent anywhere.
"""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("agentic_os.user_context", reason="W1 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from fastapi.testclient import TestClient   # noqa: E402

from agentic_os.integration import sim, ui_contract as C   # noqa: E402
from agentic_os.integration.webhook_route import handle_webhook   # noqa: E402
from tests._desktop_world import BASE, DesktopWorld   # noqa: E402
from tests.w1_world import SECRET, lead_body, sign   # noqa: E402

V1 = "/api/integrations/v1"
FUTURE = "2099-01-01T00:00:00+00:00"


@pytest.fixture
def world(tmp_path, monkeypatch):
    backend = sim.SimBackend(str(tmp_path / "sim.db"))
    for k in ("crm-key", "mail-key"):
        backend.add_credential(k, k)
    srv, _ = sim.serve(backend)
    port = srv.server_address[1]
    root = tmp_path / "w1"
    root.mkdir()
    os.chmod(root, 0o700)
    (root / "secrets.json").write_text(json.dumps({"ref/crm": "crm-key", "ref/mail": "mail-key"}))
    os.chmod(root / "secrets.json", 0o600)
    (root / "w1.json").write_text(json.dumps({
        "tenant": "local", "webhook_secrets": {"generic": SECRET},
        "bindings": [{"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "base_url": f"http://127.0.0.1:{port}"},
                     {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "base_url": f"http://127.0.0.1:{port}"},
                     {"id": "b-mail-managed", "provider": "gmail", "mode": "managed", "credential_ref": "ref/mail", "holder_kind": "managed_service",
                      "cost_model_ref": "managed/v1", "base_url": f"http://127.0.0.1:{port}"},
                     {"id": "b-mail-self", "provider": "gmail", "mode": "self_hosted", "credential_ref": "ref/mail", "holder_kind": "operator", "base_url": f"http://127.0.0.1:{port}"}],
        "routes": {"crm": "b-crm", "messaging.email": "b-mail"}}))
    w = DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_W1_DIR": str(root)})
    w.backend, w.svc = backend, w.app.state.w1
    yield w
    srv.shutdown()


def ctx_add(w, **entry):
    r = w.post("/api/context/entries", entry)
    assert r.status_code == 200, r.text
    return r.json()


def standing_body(**kw):
    return {"binding_id": "b-mail", "channel": "email", "recipient_selector": "inbound_leads", "message_classes": ["missing_info_request"],
            "operations": ["email.message.send"], "max_calls": 5, "spend_limit_minor": 0, "currency": "USD", "expires_at": FUTURE, **kw}


def key(n="k1"):
    return {"Idempotency-Key": f"test-key-{n}"}


def post(w, path, body=None, headers=None):
    return w.client.post(V1 + path, json=body if body is not None else {}, headers={"X-Agentic-CSRF": w.csrf, **(headers or {})})


# ═══ authorization: the person's own session, CSRF, no agent, human_only ════════════════════════════════
def test_every_route_needs_the_persons_session_and_every_change_needs_csrf(world):
    w = world
    anon = TestClient(w.app, base_url=BASE, raise_server_exceptions=False)
    assert anon.get(V1 + "/descriptors").status_code == 401 and anon.post(V1 + "/kill-switch", json={"on": True}).status_code in (401, 403)
    assert w.get(V1 + "/descriptors").status_code == 200
    # a session without the CSRF header may read and may not change anything
    r = w.client.post(V1 + "/kill-switch", json={"on": True})
    assert r.status_code == 403 and not w.svc.approvals.halted("local")
    assert w.client.put(V1 + "/bindings/b-mail/credential", json={"value": "x" * 12}).status_code == 403
    # another origin is refused whatever it carries
    r = w.client.post(V1 + "/kill-switch", json={"on": True}, headers={"X-Agentic-CSRF": w.csrf, "Origin": "http://evil.example"})
    assert r.status_code == 403 and not w.svc.approvals.halted("local")
    # a wrong CSRF token
    assert w.client.post(V1 + "/kill-switch", json={"on": True}, headers={"X-Agentic-CSRF": "nope"}).status_code == 403


def test_a_connected_agent_cannot_reach_any_of_these_routes(world):
    token = world.connect_agent().token
    agent = TestClient(world.app, base_url=BASE, raise_server_exceptions=False)
    for method, path in (("get", "/descriptors"), ("get", "/policies"), ("get", "/receipts"), ("get", "/bindings"), ("post", "/kill-switch"), ("post", "/policies"),
                         ("post", "/receipts/reconcile-all"), ("put", "/bindings/b-mail/credential")):
        r = getattr(agent, method)(V1 + path, headers={"Authorization": f"Bearer {token}", "X-Agentic-CSRF": world.csrf}, **({"json": {}} if method != "get" else {}))
        assert r.status_code in (401, 403), (method, path, r.status_code)
    assert not world.svc.approvals.halted("local")


def test_every_changing_route_is_in_the_table_and_human_only(world):
    mounted = {f"{m} {r.path}" for r in world.app.routes if getattr(r, "path", "").startswith(V1) for m in (getattr(r, "methods", None) or ()) if m not in ("GET", "HEAD", "OPTIONS")}
    assert mounted == set(C.ROUTES), (mounted ^ set(C.ROUTES))
    pol = C.policies()
    assert all(p.access == "human_only" and p.permission == "writes:decide" for p in pol.values())
    installed = world.app.state.route_policies                                  # what the running app enforces, merged from every module
    assert set(C.ROUTES) <= set(installed) and all(installed[r].access == "human_only" for r in C.ROUTES)


def test_the_app_advertises_the_family_and_the_hub_is_not_there_without_w1(world, tmp_path, monkeypatch):
    assert world.get("/api/desktop").json()["integrations"] is True
    monkeypatch.delenv("AGENTIC_OS_W1_DIR", raising=False)
    bare = DesktopWorld(tmp_path / "bare", monkeypatch, apps=True)
    assert bare.get("/api/desktop").json()["integrations"] is False
    assert bare.get(V1 + "/descriptors").status_code == 404


def test_unknown_fields_and_bad_bodies_are_refused_with_the_fields_named(world):
    r = post(world, "/kill-switch", {"on": True, "sneaky": 1})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "unknown_field" and r.json()["detail"]["fields"][0]["path"] == "/sneaky"
    assert post(world, "/kill-switch", {"on": "yes"}).status_code == 422
    assert not world.svc.approvals.halted("local")


# ═══ descriptors and schemas ════════════════════════════════════════════════════════════════════════════
def test_descriptors_are_generic_and_mode_neutral(world):
    d = world.get(V1 + "/descriptors").json()
    assert d["schema"] == "aos.integration-ui/v1" and d["kind"] == "descriptors" and d["tenant"] == "local"
    assert all(d["features"][k] for k in ("policies", "kill_switch", "receipts", "bindings", "routes", "context_schemas", "credential_write", "timelines"))
    assert {c["id"] for c in d["capabilities"]} == {"comms.send", "crm.person.upsert", "crm.opportunity.create", "crm.opportunity.update_stage", "crm.company.upsert", "social.post.publish", "billing.refund.execute",
                                                    "calendar.event.create", "calendar.event.reschedule", "calendar.event.cancel"}
    send = next(c for c in d["capabilities"] if c["id"] == "comms.send")
    assert send["effect"] == "external_communication" and send["card"] == "external_communication" and send["roles"] == ["messaging.email"]
    assert [r["id"] for r in d["roles"]] == ["crm", "messaging.email"]
    modes = d["connectivity_modes"]
    assert [m["id"] for m in modes] == ["direct", "self_hosted", "managed"] and all(set(m) == {"id", "label", "description"} for m in modes)
    assert not any(k in json.dumps(modes).lower() for k in ("recommend", "preferred", "default", "best"))
    assert {"whatsapp_business", "gmail", "twenty"} <= {p["id"] for p in d["providers"]}
    assert [c["id"] for c in d["channels"]] and all("masked_example" in c["recipient"] for c in d["channels"])
    assert {m["id"] for m in d["message_classes"]} == {"acknowledgement", "appointment_confirmation", "appointment_reminder", "approved_quote_followup", "missing_info_request", "agreed_action_reminder"}
    assert "discount" in {n["id"] for n in d["never_automatic"]}
    assert {v["id"] for v in d["vocabularies"]["receipt_state"]} == {"pending", "sent", "confirmed", "unknown_outcome", "failed", "refused"}
    assert {v["id"] for v in d["vocabularies"]["policy_state"]} >= {"active", "paused", "halted", "revoked", "expired", "needs_reauthorization", "shadow"}
    assert any(c["code"] == "outcome_unknown" for c in d["vocabularies"]["codes"])
    assert d["timelines"] == [{"kind": "lead", "label": "Leads", "subject_label": "Lead"}]
    assert "w1" not in json.dumps({k: v for k, v in d.items() if k != "tenant"}).lower()          # no workflow's name in the generic descriptors


def test_every_context_schema_agrees_with_the_capabilitys_own_validator(world):
    from agentic_os.integration import context_keys
    keys = {k["key"]: k for k in world.get(V1 + "/context-schemas").json()["keys"]}
    assert {"qualify.criteria", "escalate.rules", "business.hours", "comms.quiet_hours", "comms.max_per_week", "scheduling.slot_minutes"} <= set(keys)
    declared = context_keys.declared_keys()
    for name, k in keys.items():
        assert k["value"].get("title") or k["value"]["type"] != "object", name
        if not k["editable"]:
            continue
        assert C.check(k["value"], k["example"]) == [], name                 # the example the form shows is valid by the schema ...
        assert declared[name].validate is None or declared[name].validate(k["example"]), name       # ... and by the capability's own validator
    assert keys["qualify.criteria"]["multiple"] is True and keys["comms.sent_last_7d"]["editable"] is False
    assert [o["value"] for o in keys["qualify.criteria"]["value"]["properties"]["when"]["properties"]["op"]["enum"]] == list(C.OPS)


def test_the_validator_endpoint_names_the_field_and_says_it_in_plain_words(world):
    ok = post(world, "/context-schemas/validate", {"key": "qualify.criteria", "value": {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}})
    assert ok.status_code == 200 and ok.json()["ok"] is True and ok.json()["errors"] == []
    bad = post(world, "/context-schemas/validate", {"key": "qualify.criteria", "value": {"id": "Budget!", "when": {"field": "budget", "op": "approx", "value": 1}, "weight": 500}}).json()
    paths = {e["path"]: e for e in bad["errors"]}
    assert bad["ok"] is False and bad["value"] is None
    assert paths["/weight"]["code"] == "max" and paths["/weight"]["message"] == "A weight is from 1 to 100."
    assert paths["/id"]["code"] == "pattern" and "lowercase" in paths["/id"]["message"] and paths["/when/op"]["code"] == "enum"
    assert post(world, "/context-schemas/validate", {"key": "comms.sent_last_7d", "value": 3}).status_code == 422          # a fact is not settable
    assert post(world, "/context-schemas/validate", {"key": "no.such.key", "value": 3}).status_code == 404
    hours = post(world, "/context-schemas/validate", {"key": "business.hours", "value": {"timezone": "Mars/Base", "days": {"mon": [["17:00", "09:00"]]}}}).json()
    assert {e["path"] for e in hours["errors"]} == {"/timezone", "/days/mon/0"}
    # the same value saved through the context route is accepted when valid and the schema's friendly message matches the validator's refusal when not
    saved = ctx_add(world, kind="convention", key="qualify.criteria", value={"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True})
    assert saved["declared_by"] == ["acquisition.lead_qualification"]
    refused = world.post("/api/context/entries", {"kind": "convention", "key": "qualify.criteria", "value": {"id": "x", "when": {"field": "a", "op": "==", "value": 1}, "weight": 500}})
    assert refused.status_code == 422 and refused.json()["detail"]["error"] == "bad_criterion"


# ═══ standing authorization ═════════════════════════════════════════════════════════════════════════════
def test_the_policy_form_comes_from_the_connections_provider(world):
    f = world.get(V1 + "/policy-schema?binding_id=b-mail").json()["form"]
    assert f["properties"]["channel"]["enum"] == [{"value": "email", "label": "Email"}]
    assert [o["value"] for o in f["properties"]["operations"]["items"]["enum"]] == ["email.message.send"]
    assert "message_classes" in f["required"] and "expires_at" in f["required"] and "max_calls" in f["required"]
    assert {n["id"] for n in f["properties"]["message_classes"]["alwaysNeedsYou"]} >= {"discount", "dispute"}
    assert "discount" not in [o["value"] for o in f["properties"]["message_classes"]["items"]["enum"]]
    assert world.get(V1 + "/policy-schema?binding_id=nope").status_code == 404
    g = world.get(V1 + "/policy-schema?binding_id=b-crm&authority=terms_grant").json()["form"]
    assert {o["value"] for o in g["properties"]["operations"]["items"]["enum"]} == {"crm.person.upsert", "crm.company.upsert", "crm.opportunity.create", "crm.opportunity.update_stage"}


def test_create_inspect_pause_resume_mode_revoke_a_standing_policy(world):
    w = world
    r = post(w, "/policies", standing_body(policy_id="pol-1"))
    assert r.status_code == 201 and r.json()["created"] is True
    p = r.json()["policy"]
    assert p["state"] == "active" and p["authority"] == "standing_policy" and p["binding"]["mode"] == "direct" and p["limits"]["calls_left"] == 5 and p["granted_by"] == "person:local-owner"
    # the same request again changes nothing; the same id with other terms is refused
    again = post(w, "/policies", standing_body(policy_id="pol-1"))
    assert again.status_code == 200 and again.json()["created"] is False
    other = post(w, "/policies", standing_body(policy_id="pol-1", max_calls=6))
    assert other.status_code == 409 and other.json()["detail"]["error"] == "policy_exists"
    assert [x["policy_id"] for x in w.get(V1 + "/policies").json()["items"]] == ["pol-1"]
    assert w.get(V1 + "/policies?state=revoked").json()["items"] == [] and w.get(V1 + "/policies/pol-1").json()["events"][0]["event"] == "registered"
    # pause and resume are idempotent
    for _ in range(2):
        assert post(w, "/policies/pol-1/pause", {"reason": "taking a look"}).json()["policy"]["state"] == "paused"
    assert w.svc.standing.store.state("local", "pol-1")["killed"] is True
    assert [e["event"] for e in w.get(V1 + "/policies/pol-1").json()["events"]].count("killed") == 1
    assert post(w, "/policies/pol-1/resume").json()["policy"]["state"] == "active"
    # watching only, recorded with who and why
    assert post(w, "/policies/pol-1/mode", {"mode": "shadow"}).status_code == 422             # a reason is required
    assert post(w, "/policies/pol-1/mode", {"mode": "shadow", "reason": "see what it would do"}).json()["policy"]["state"] == "shadow"
    assert w.get(V1 + "/policies/pol-1/shadow-report").json()["evaluated"] == 0
    assert post(w, "/policies/pol-1/mode", {"mode": "enforce", "reason": "ready"}).json()["policy"]["state"] == "active"
    # revoke is permanent and idempotent; nothing else can change it
    for _ in range(2):
        assert post(w, "/policies/pol-1/revoke", {"reason": "not needed"}).json()["policy"]["state"] == "revoked"
    assert [e["event"] for e in w.get(V1 + "/policies/pol-1").json()["events"]].count("revoked") == 1
    assert post(w, "/policies/pol-1/resume").status_code == 409
    assert post(w, "/policies/nope/revoke").status_code == 404


@pytest.mark.parametrize("change,field", [
    ({"message_classes": ["discount"]}, "/message_classes/0"),
    ({"message_classes": []}, "/message_classes"),
    ({"expires_at": None}, "/expires_at"),
    ({"max_calls": 0}, "/max_calls"),
    ({"max_calls": None}, "/max_calls"),
    ({"channel": "carrier-pigeon"}, "/channel"),
    ({"operations": ["email.message.read"]}, "/operations/0"),
    ({"currency": "usd"}, "/currency"),
    ({"expires_at": "tomorrow"}, "/expires_at"),
])
def test_a_policy_the_form_does_not_allow_is_refused_with_the_field_and_changes_nothing(world, change, field):
    body = {**standing_body(), **change}
    body = {k: v for k, v in body.items() if v is not None}
    r = post(world, "/policies", body)
    assert r.status_code == 422, r.text
    assert field in {f["path"] for f in r.json()["detail"]["fields"]}
    assert world.get(V1 + "/policies").json()["items"] == []


def test_the_domain_can_still_refuse_what_the_form_allows(world):
    r = post(world, "/policies", standing_body(binding_id="b-crm", channel="email", operations=["crm.person.upsert"]))
    assert r.status_code == 422 and r.json()["detail"]["error"] in ("invalid", "refused")
    r = post(world, "/policies", standing_body(expires_at="2001-01-01T00:00:00+00:00"))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "already_expired"
    assert post(world, "/policies", standing_body(binding_id="nope")).status_code == 422
    assert post(world, "/policies", {**standing_body(), "granted_by": "someone-else"}).status_code == 422            # the actor is never in a body


def test_a_revision_is_a_new_policy_and_ends_the_old_one(world):
    w = world
    post(w, "/policies", standing_body(policy_id="pol-a"))
    r = post(w, "/policies/pol-a/revise", {"max_calls": 9, "reason": "more headroom"})
    assert r.status_code == 201
    new, old = r.json()["policy"], r.json()["replaced"]
    assert new["policy_id"] != "pol-a" and new["limits"]["max_calls"] == 9 and new["limits"]["calls_used"] == 0 and new["replaces"] == "pol-a" and new["state"] == "active"
    assert old["state"] == "revoked" and old["replaced_by"] == new["policy_id"] and new["message_classes"] == ["missing_info_request"]
    # a refused revision leaves the original alone
    bad = post(w, f"/policies/{new['policy_id']}/revise", {"message_classes": ["discount"]})
    assert bad.status_code == 422 and w.get(V1 + f"/policies/{new['policy_id']}").json()["policy"]["state"] == "active"
    assert post(w, f"/policies/{new['policy_id']}/revise", {"binding_id": "b-mail-self"}).status_code == 422
    assert post(w, "/policies/pol-a/revise", {"max_calls": 3}).status_code == 409                                  # already ended


def test_terms_grants_are_listed_and_revised_with_the_same_routes(world):
    w = world
    r = post(w, "/policies", {"authority": "terms_grant", "policy_id": "g-1", "binding_id": "b-crm", "operations": ["crm.person.upsert"], "max_calls": 10, "spend_limit_minor": 0,
                              "currency": "USD", "expires_at": FUTURE})
    assert r.status_code == 201 and r.json()["policy"]["authority"] == "terms_grant" and r.json()["policy"]["binding"]["mode"] == "self_hosted"
    assert [x["authority"] for x in w.get(V1 + "/policies?authority=terms_grant").json()["items"]] == ["terms_grant"]
    assert post(w, "/policies/g-1/pause").status_code == 422                                                       # only the stop-everything switch pauses a grant
    assert post(w, "/policies/g-1/revoke", {"reason": "done"}).json()["policy"]["state"] == "revoked"


def test_the_kill_switch_stops_everything_and_turning_it_off_again_is_a_choice(world):
    w = world
    post(w, "/policies", standing_body(policy_id="pol-k"))
    k0 = w.get(V1 + "/kill-switch").json()
    assert k0["halted"] is False and k0["affects"]["active_policies"] == 1
    for _ in range(2):
        k = post(w, "/kill-switch", {"on": True, "reason": "something looks wrong"}, headers=key("kill")).json()
    assert k["halted"] is True and k["by"] == "person:local-owner" and k["reason"] == "something looks wrong" and w.svc.approvals.halted("local")
    assert w.get(V1 + "/policies/pol-k").json()["policy"]["state"] == "halted"
    assert [e["event"] for e in w.svc.standing.store.events("local", "*")].count("killed") == 1          # a second 'on' wrote nothing
    assert post(w, "/kill-switch", {"on": False, "reason": "checked"}).json()["halted"] is False
    assert w.get(V1 + "/policies/pol-k").json()["policy"]["state"] == "active"
    assert w.get(V1 + "/usage").json()["halted"] is False


def test_usage_totals_per_currency_and_flags_what_is_ending(world):
    w = world
    post(w, "/policies", standing_body(policy_id="pol-u1", spend_limit_minor=500))
    import datetime as dt
    soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).isoformat()
    post(w, "/policies", standing_body(policy_id="pol-u2", expires_at=soon, max_calls=3))
    u = w.get(V1 + "/usage").json()
    assert u["groups"] == [{"currency": "USD", "spent_minor": 0, "spend_limit_minor": 500, "calls_used": 0, "max_calls": 8, "policies": 2}]
    assert [x["policy_id"] for x in u["expiring_soon"]] == ["pol-u2"]
    assert set(u) >= {"groups", "halted", "expiring_soon", "needs_reauthorization", "as_of"}


def test_pagination_is_by_opaque_cursor_and_refuses_a_bad_one(world):
    w = world
    for i in range(5):
        post(w, "/policies", standing_body(policy_id=f"pol-p{i}"))
    first = w.get(V1 + "/policies?limit=2").json()
    assert len(first["items"]) == 2 and first["total"] == 5 and first["next_cursor"]
    second = w.get(V1 + f"/policies?limit=2&cursor={first['next_cursor']}").json()
    third = w.get(V1 + f"/policies?limit=2&cursor={second['next_cursor']}").json()
    ids = [x["policy_id"] for x in first["items"] + second["items"] + third["items"]]
    assert len(ids) == len(set(ids)) == 5 and third["next_cursor"] is None
    assert w.get(V1 + "/policies?cursor=garbage").status_code == 422 and w.get(V1 + "/policies?limit=0").status_code == 422 and w.get(V1 + "/policies?limit=500").status_code == 422


# ═══ idempotency ════════════════════════════════════════════════════════════════════════════════════════
def test_an_idempotency_key_replays_the_first_answer_and_a_different_body_is_a_conflict(world):
    w = world
    a = post(w, "/policies", standing_body(), headers=key("p1"))
    assert a.status_code == 201 and "idempotent-replay" not in a.headers
    b = post(w, "/policies", standing_body(), headers=key("p1"))
    assert b.status_code == 201 and b.headers["idempotent-replay"] == "true" and b.json() == a.json()
    assert len(w.get(V1 + "/policies").json()["items"]) == 1                                  # one policy: the id was generated once
    c = post(w, "/policies", standing_body(max_calls=4), headers=key("p1"))
    assert c.status_code == 409 and c.json()["detail"]["error"] == "idempotency_conflict"
    assert post(w, "/policies", standing_body(), headers={"Idempotency-Key": "short"}).status_code == 422
    # a refused attempt is not stored: fixing the cause under the same key works
    bad = post(w, "/policies", standing_body(max_calls=0), headers=key("p2"))
    assert bad.status_code == 422
    assert post(w, "/policies", standing_body(max_calls=2), headers=key("p2")).status_code == 201


def test_the_idempotency_store_survives_a_restart(world, tmp_path, monkeypatch):
    a = post(world, "/policies", standing_body(), headers=key("r1"))
    assert a.status_code == 201
    world.restart()
    b = post(world, "/policies", standing_body(), headers=key("r1"))
    assert b.status_code == 201 and b.headers["idempotent-replay"] == "true" and b.json()["policy"]["policy_id"] == a.json()["policy"]["policy_id"]


# ═══ the whole W1 path through the generic screens: policy, receipts, unknown outcome, reconcile, release ═══
def lead(w, n, **kw):
    body = lead_body(n, **kw)
    assert handle_webhook(w.svc.inbox, "generic", "POST", {}, sign(SECRET, body), body).status == 200


def crm_and_standing(w):
    ctx_add(w, kind="convention", key="qualify.criteria", value={"id": "postcode", "label": "Postcode", "when": {"field": "postcode", "op": "!=", "value": ""}, "weight": 1, "required": False})
    assert post(w, "/policies", {"authority": "terms_grant", "policy_id": "g-crm", "binding_id": "b-crm", "operations": ["crm.person.upsert", "crm.opportunity.create"],
                                 "max_calls": 10, "currency": "USD", "expires_at": FUTURE}).status_code == 201
    assert post(w, "/policies", standing_body(policy_id="pol-live")).status_code == 201
    w.svc.config.crm_grant_id, w.svc.config.standing_policy_id = "g-crm", "pol-live"


def test_receipts_list_filter_and_a_follow_up_under_a_standing_policy_shows_what_authorized_it(world):
    w = world
    crm_and_standing(w)
    lead(w, 1, fields={"postcode": None})
    w.svc.work()
    items = w.get(V1 + "/receipts").json()
    assert items["counts"] == {"sent": 3} or set(items["counts"]) <= {"sent", "confirmed"}
    msg = next(r for r in items["items"] if r["capability"] == "comms.send")
    assert msg["state"] == "sent" and msg["authority"] == {"kind": "standing_policy", "id": "pol-live", "label": "Standing permission pol-live"} and msg["recipient"].startswith("l")
    assert msg["allowed_actions"] == [] and msg["binding"]["provider_label"] and msg["title"].startswith("Message to ")
    assert {r["authority"]["kind"] for r in items["items"]} == {"terms_grant", "standing_policy"}
    only = w.get(V1 + "/receipts?authority_kind=standing_policy").json()
    assert [r["effect_id"] for r in only["items"]] == [msg["effect_id"]]
    assert [r["effect_id"] for r in w.get(V1 + "/receipts?policy_id=pol-live").json()["items"]] == [msg["effect_id"]]
    detail = w.get(V1 + f"/receipts/{msg['effect_id']}").json()
    assert detail["receipt"]["effect_id"] == msg["effect_id"] and [t["phase"] for t in detail["trail"]][:1] and detail["log"]
    act = w.get(V1 + "/policies/pol-live/activity").json()
    assert [a["effect_id"] for a in act["items"]] == [msg["effect_id"]] and act["items"][0]["receipt_state"] == "sent" and act["items"][0]["outcome"] == "allowed"
    assert w.get(V1 + "/policies/pol-live").json()["policy"]["limits"]["calls_used"] == 1
    assert w.get(V1 + "/receipts/nope").status_code == 404


def test_a_permission_given_on_the_screen_is_the_one_the_workflow_runs_under_and_taking_it_back_returns_to_asking(world):
    w = world
    ctx_add(w, kind="convention", key="qualify.criteria", value={"id": "postcode", "label": "Postcode", "when": {"field": "postcode", "op": "!=", "value": ""}, "weight": 1, "required": False})
    assert post(w, "/policies", {"authority": "terms_grant", "policy_id": "g-crm", "binding_id": "b-crm", "operations": ["crm.person.upsert", "crm.opportunity.create"],
                                 "max_calls": 10, "currency": "USD", "expires_at": FUTURE}).status_code == 201
    assert post(w, "/policies", standing_body(policy_id="pol-screen")).status_code == 201          # nothing is set in the service's own configuration
    assert w.svc.config.standing_policy_id == "" and w.svc.config.crm_grant_id == ""
    lead(w, 11, fields={"postcode": None})
    w.svc.work()
    assert (w.svc.config.standing_policy_id, w.svc.config.crm_grant_id) == ("pol-screen", "g-crm")
    sent = [r for r in w.get(V1 + "/receipts").json()["items"] if r["capability"] == "comms.send"]
    assert [r["authority"]["id"] for r in sent] == ["pol-screen"] and w.get("/api/approvals").json()["waiting"] == []            # no card: the person allowed it
    # taking it back: the next follow-up is no longer sent on its own, it waits for the person
    post(w, "/policies/pol-screen/revoke", {"reason": "not any more"})
    lead(w, 12, fields={"postcode": None})
    w.svc.work()
    assert w.svc.config.standing_policy_id == ""
    assert len([r for r in w.get(V1 + "/receipts").json()["items"] if r["capability"] == "comms.send"]) == 1
    assert [c["title"] for c in w.get("/api/approvals").json()["waiting"]] == ["Send a follow-up to l***@example.invalid"]
    # and a pause does the same, while the stop-everything switch stops the lot
    post(w, "/policies", standing_body(policy_id="pol-two"))
    post(w, "/policies/pol-two/pause")
    w.svc.work()
    assert w.svc.config.standing_policy_id == ""


def test_an_unknown_outcome_is_seen_reconciled_and_never_retried(world):
    w = world
    crm_and_standing(w)
    w.backend.arm_fault("messages", "timeout_after_accept")
    lead(w, 2, fields={"postcode": None})
    w.svc.work()
    unknown = w.get(V1 + "/receipts?state=unknown_outcome").json()["items"]
    assert len(unknown) == 1 and unknown[0]["allowed_actions"] == ["reconcile"] and unknown[0]["next"] == "reconcile_before_any_retry"
    eid = unknown[0]["effect_id"]
    sent_before = len(w.backend.messages())
    w.svc.work()                                                                              # a later pass, a scheduler tick: nothing resends it
    w.svc.tick()
    assert len(w.backend.messages()) == sent_before and w.get(V1 + f"/receipts/{eid}").json()["receipt"]["state"] == "unknown_outcome"
    assert post(w, f"/receipts/{eid}/release", {"reason": "try again please"}).status_code == 409           # not releasable while unknown
    r = post(w, f"/receipts/{eid}/reconcile", headers=key("rec1"))
    assert r.status_code == 200 and r.json()["changed"] is True and r.json()["receipt"]["state"] == "confirmed" and "confirms it went out" in r.json()["outcome_words"]
    assert len(w.backend.messages()) == sent_before                                          # reconciling asked; it sent nothing
    assert post(w, f"/receipts/{eid}/reconcile").status_code == 409                          # nothing left to reconcile
    assert w.get(V1 + "/receipts?state=unknown_outcome").json()["items"] == []


def test_an_absent_effect_is_released_only_by_a_person_with_a_recorded_reason(world):
    w = world
    crm_and_standing(w)
    w.backend.arm_fault("messages", "timeout_before_accept")
    lead(w, 3, fields={"postcode": None})
    w.svc.work()
    [u] = w.get(V1 + "/receipts?state=unknown_outcome").json()["items"]
    eid = u["effect_id"]
    r = post(w, f"/receipts/{eid}/reconcile").json()
    assert r["receipt"]["state"] == "failed" and r["receipt"]["code"] == "absent_at_reconcile" and r["receipt"]["allowed_actions"] == ["release"] and "probably never sent" in r["outcome_words"]
    assert len(w.backend.messages()) == 0
    assert post(w, f"/receipts/{eid}/release", {}).status_code == 422                          # a reason is required
    assert post(w, f"/receipts/{eid}/release", {"reason": "x"}).status_code == 422             # and it is a few words
    ok = post(w, f"/receipts/{eid}/release", {"reason": "the provider has no trace of it"}, headers=key("rel1"))
    assert ok.status_code == 200 and ok.json()["released"] is True and len(w.backend.messages()) == 0            # released, not sent
    replay = post(w, f"/receipts/{eid}/release", {"reason": "the provider has no trace of it"}, headers=key("rel1"))
    assert replay.headers["idempotent-replay"] == "true"
    audit = [a for a in w.svc.approvals.audit_rows("local", eid) if a["phase"] == "released_for_retry"]
    assert len(audit) == 1 and audit[0]["principal"] == "person:local-owner" and "no trace" in audit[0]["detail"]


def test_reconcile_all_checks_every_unknown_outcome_once(world):
    w = world
    crm_and_standing(w)
    w.backend.arm_fault("messages", "timeout_after_accept")
    lead(w, 4, fields={"postcode": None})
    w.svc.work()
    out = post(w, "/receipts/reconcile-all").json()["reconciled"]
    assert list(out.values()) == ["confirmed"]


def test_the_timeline_tells_what_happened_to_a_lead_in_words(world):
    w = world
    crm_and_standing(w)
    lead(w, 5, fields={"postcode": None})
    w.svc.work()
    subjects = w.get(V1 + "/timelines/lead").json()
    assert subjects["total"] == 1 and subjects["items"][0]["state_label"]
    sid = subjects["items"][0]["id"]
    t = w.get(V1 + f"/timelines/lead/{sid}").json()
    titles = [e["title"] for e in t["events"]]
    assert titles[0] == "The lead arrived" and any(x.startswith("Scored") for x in titles) and any("follow-up" in x.lower() for x in titles)
    assert t["subject"]["summary"] and all(set(e) >= {"seq", "at", "kind", "title", "tone", "detail", "ref"} for e in t["events"])
    assert any(e["ref"] and e["ref"]["kind"] == "receipt" for e in t["events"])
    assert w.get(V1 + "/timelines/lead/nope").status_code == 404 and w.get(V1 + "/timelines/nothing").status_code == 404


# ═══ approval cards: typed, with the generic rows still complete ════════════════════════════════════════
def test_an_external_communication_card_is_typed_and_its_rows_still_say_the_same(world):
    w = world
    ctx_add(w, kind="convention", key="qualify.criteria", value={"id": "postcode", "label": "Postcode", "when": {"field": "postcode", "op": "!=", "value": ""}, "weight": 1, "required": False})
    lead(w, 6, fields={"postcode": None})
    for _ in range(4):
        w.svc.work()
        waiting = w.get("/api/approvals").json()["waiting"]
        crm = [c for c in waiting if "CRM" in c["title"]]
        for c in crm:
            assert c["typed"] is None                                                                  # a record write has no typed card: the rows are the form
            w.post(f"/api/approvals/outbound/{c['id']}/decision", {"decision": "approve", "digest": c["digest"]})
    [card] = [c for c in w.get("/api/approvals").json()["waiting"] if c["title"].startswith("Send a follow-up")]
    t = card["typed"]
    assert t["schema"] == "aos.approval-card/external-communication/v1" and t["kind"] == "external_communication"
    assert t["recipient"]["display"].startswith("l") and "***" in t["recipient"]["display"] and "lead6@" not in json.dumps(t)          # masked
    assert t["channel"] == "email" and t["message"]["text"] and t["message"]["message_class"] == "missing_info_request"
    assert t["binding"]["mode"] == "direct" and t["cost"]["currency"] and t["consent"]["status"] == "granted" and t["provider_policy"]["allowed"] is True
    assert t["authorization"]["kind"] == "per_action" and t["authorization"]["standing"]["covered"] is False and t["authorization"]["standing"]["reason"]
    assert t["delivery"]["send"] in ("now", "scheduled") and "window" in t and t["sendable_as_it_stands"] is True
    rows = dict(map(tuple, ((r["label"], r["value"]) for r in card["changes"])))
    assert rows["Message"] == t["message"]["text"] and "direct" in rows["Connection"] and "granted" in rows["Consent"]          # the generic fallback is complete


# ═══ connectivity ═══════════════════════════════════════════════════════════════════════════════════════
def test_bindings_show_onboarding_status_without_a_credential_value(world):
    items = world.get(V1 + "/bindings").json()["items"]
    assert {b["binding_id"] for b in items} == {"b-crm", "b-mail", "b-mail-managed", "b-mail-self"}
    mail = next(b for b in items if b["binding_id"] == "b-mail")
    assert mail["credential"] == {"present": True, "ref": "ref/mail"} and "mail-key" not in json.dumps(items) and mail["roles"] == ["messaging.email"]
    assert mail["setup"]["state"] == "setup_needed" and any(n["code"] == "no_connectivity_check_available" for n in mail["setup"]["needed"])
    managed = next(b for b in items if b["binding_id"] == "b-mail-managed")
    assert managed["metered"] is True and mail["metered"] is False
    full = world.get(V1 + "/bindings/b-mail").json()["binding"]
    assert full["status"]["connectivity"]["status"] == "not_checked" and full["status"]["schema"] and full["status"]["capability_class"]["source"] == "integration_status.yaml"
    assert world.get(V1 + "/bindings/none").status_code == 404
    cat = world.get(V1 + "/providers").json()["items"]
    gmail = next(p for p in cat if p["id"] == "gmail")
    assert gmail["modes"] == ["direct", "self_hosted", "managed"] and gmail["channels"] == ["email"]


def test_a_binding_is_created_edited_with_its_effects_named_and_its_credential_is_write_only(world):
    w = world
    form = w.get(V1 + "/binding-schema").json()["form"]
    assert [o["value"] for o in form["properties"]["mode"]["enum"]] == ["direct", "self_hosted", "managed"] and "default" not in form["properties"]["mode"]
    body = {"binding_id": "b-wa", "provider": "whatsapp_business", "mode": "direct", "environment": "sandbox", "credential_ref": "ref/wa", "holder_kind": "customer", "holder_id": "owner"}
    r = post(w, "/bindings", body)
    assert r.status_code == 201 and r.json()["binding"]["credential"]["present"] is False
    assert post(w, "/bindings", body).status_code == 200 and post(w, "/bindings", {**body, "mode": "managed"}).status_code == 409
    assert post(w, "/bindings", {**body, "binding_id": "b-x", "mode": "teleport"}).status_code == 422
    assert post(w, "/bindings", {**body, "binding_id": "b-y", "base_url": "ftp://x"}).status_code == 422
    # the credential: write-only
    c = w.client.put(V1 + "/bindings/b-wa/credential", json={"value": "line-one\nline-two"}, headers={"X-Agentic-CSRF": w.csrf})
    assert c.status_code == 422
    secret = "wa-secret-" + "0123456789abcdef"
    c = w.client.put(V1 + "/bindings/b-wa/credential", json={"value": secret}, headers={"X-Agentic-CSRF": w.csrf})
    assert c.status_code == 200 and c.json()["credential"] == {"present": True, "ref": "ref/wa"} and secret not in c.text
    assert secret not in w.get(V1 + "/bindings/b-wa").text and secret not in json.dumps(w.svc.approvals.audit_rows("local")) and oct(os.stat(w.svc.secrets.path).st_mode & 0o777) == "0o600"
    assert w.svc.secrets.get("ref/wa") == secret
    # editing a field that is part of what an authorization was given for names what it ends
    post(w, "/policies", standing_body(policy_id="pol-bx"))
    r = w.client.put(V1 + "/bindings/b-mail", json={"base_url": "http://127.0.0.1:9"}, headers={"X-Agentic-CSRF": w.csrf})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "confirmation_required" and r.json()["detail"]["voids"][0]["id"] == "pol-bx"
    r = w.client.put(V1 + "/bindings/b-mail", json={"base_url": "http://127.0.0.1:9", "confirm_voids": True}, headers={"X-Agentic-CSRF": w.csrf})
    assert r.status_code == 200 and w.get(V1 + "/policies/pol-bx").json()["policy"]["state"] == "needs_reauthorization"
    # provider, mode and environment cannot change under one id
    assert w.client.put(V1 + "/bindings/b-mail", json={"mode": "managed"}, headers={"X-Agentic-CSRF": w.csrf}).status_code == 422


def test_attestation_and_check_are_recorded_by_the_person(world):
    w = world
    r = post(w, "/bindings/b-mail/check")
    assert r.status_code == 200 and r.json()["binding"]["status"]["connectivity"]["status"] == "not_run"
    bad = post(w, "/bindings/b-mail/attestations", {"item": "x", "state": "maybe"})
    assert bad.status_code == 422
    assert post(w, "/bindings/nope/check").status_code == 404


def test_roles_list_candidates_without_preferring_a_mode(world):
    items = {r["role"]: r for r in world.get(V1 + "/roles").json()["items"]}
    mail = items["messaging.email"]
    assert mail["binding_id"] == "b-mail" and {c["binding_id"] for c in mail["candidates"]} == {"b-mail", "b-mail-managed", "b-mail-self"}
    assert items["crm"]["binding_id"] == "b-crm" and [c["binding_id"] for c in items["crm"]["candidates"]] == ["b-crm"]
    assert all(set(c) >= {"binding_id", "mode", "metered", "setup_state", "authorizations"} for c in mail["candidates"])


def test_switching_a_connection_voids_what_was_given_and_asks_again(world):
    w = world
    crm_and_standing(w)
    prev = post(w, "/roles/messaging.email/switch-preview", {"to_binding_id": "b-mail-self"})
    assert prev.status_code == 200
    p = prev.json()
    assert p["from"]["binding_id"] == "b-mail" and p["to"]["binding_id"] == "b-mail-self" and p["needs_paid_authorization"] is False and p["metered"] is False
    assert [v["id"] for v in p["voids"]] == ["pol-live"] and p["reauthorization_required"][0]["suggested"]["binding_id"] == "b-mail-self"
    assert p["setup"]["state"] == "setup_needed" and p["warnings"] == ["setup_needed"] and p["preview_digest"]
    assert w.svc.route("messaging.email") == "b-mail"                                                     # a preview changes nothing
    # what the person confirmed must be what would happen now
    stale = post(w, "/roles/messaging.email/switch", {"to_binding_id": "b-mail-self", "preview_digest": "0" * 64})
    assert stale.status_code == 409 and stale.json()["detail"]["error"] == "stale_preview" and stale.json()["detail"]["preview"]["preview_digest"] == p["preview_digest"]
    assert w.svc.route("messaging.email") == "b-mail"
    ok = post(w, "/roles/messaging.email/switch", {"to_binding_id": "b-mail-self", "preview_digest": p["preview_digest"], "reason": "moved to my own server"}, headers=key("sw1"))
    assert ok.status_code == 200 and ok.json()["switched"] is True and ok.json()["role"]["binding_id"] == "b-mail-self"
    assert [v["id"] for v in ok.json()["voided"]] == ["pol-live"] and ok.json()["reauthorization_required"][0]["suggested"]["max_calls"] == 5
    assert w.get(V1 + "/policies/pol-live").json()["policy"]["state"] == "revoked"
    assert w.svc.route("messaging.email") == "b-mail-self" and [h["binding_id"] for h in w.svc.route_history("messaging.email")] == ["b-mail", "b-mail-self"]
    again = post(w, "/roles/messaging.email/switch", {"to_binding_id": "b-mail-self", "preview_digest": p["preview_digest"], "reason": "moved to my own server"}, headers=key("sw1"))
    assert again.headers["idempotent-replay"] == "true"
    # nothing follows: a new message on the new connection needs a fresh permission, and the one that ended is not offered again
    assert post(w, "/roles/messaging.email/switch-preview", {"to_binding_id": "b-mail-self"}).status_code == 409           # already the one in use
    # the suggested body is a valid create body for the new connection
    sug = ok.json()["reauthorization_required"][0]["suggested"]
    assert post(w, "/policies", {**sug, "expires_at": FUTURE}).status_code == 201


def test_switching_to_a_metered_connection_needs_an_explicit_paid_authorization_and_never_happens_by_itself(world):
    w = world
    p = post(w, "/roles/messaging.email/switch-preview", {"to_binding_id": "b-mail-managed"}).json()
    assert p["metered"] is True and p["needs_paid_authorization"] is True and p["paid_authorization_form"]["required"] == ["cost_cap_minor", "currency", "expires_at"]
    body = {"to_binding_id": "b-mail-managed", "preview_digest": p["preview_digest"]}
    no = post(w, "/roles/messaging.email/switch", body)
    assert no.status_code == 422 and no.json()["detail"]["error"] == "paid_connectivity_not_authorized" and w.svc.route("messaging.email") == "b-mail"
    bad = post(w, "/roles/messaging.email/switch", {**body, "paid_authorization": {"cost_cap_minor": -1, "currency": "USD", "expires_at": FUTURE}})
    assert bad.status_code == 422 and w.svc.route("messaging.email") == "b-mail"
    wrong = post(w, "/roles/messaging.email/switch", {**body, "paid_authorization": {"authorization_id": "pa_nope"}})
    assert wrong.status_code == 422 and w.svc.route("messaging.email") == "b-mail"
    ok = post(w, "/roles/messaging.email/switch", {**body, "paid_authorization": {"cost_cap_minor": 2000, "currency": "USD", "expires_at": FUTURE}})
    assert ok.status_code == 200 and ok.json()["paid_authorization_id"].startswith("pa_") and w.svc.route("messaging.email") == "b-mail-managed"
    assert w.get(V1 + "/paid-authorization-schema").json()["form"]["required"] == ["cost_cap_minor", "currency", "expires_at"]
    [pa] = w.get(V1 + "/paid-authorizations").json()["items"]
    assert (pa["from_binding_id"], pa["to_binding_id"], pa["cost_cap_minor"], pa["state"]) == ("b-mail", "b-mail-managed", 2000, "active")
    assert post(w, f"/paid-authorizations/{pa['authorization_id']}/revoke").json()["authorization"]["state"] == "revoked"
    # the authorization is bound to exactly this pair: it does not authorize a switch from some other connection
    back = post(w, "/roles/messaging.email/switch-preview", {"to_binding_id": "b-mail"}).json()
    assert back["metered"] is False and back["needs_paid_authorization"] is False


def test_a_role_only_accepts_connections_of_its_own_providers_and_consent_carry_over_is_explicit(world):
    w = world
    assert post(w, "/roles/messaging.email/switch-preview", {"to_binding_id": "b-crm"}).status_code == 422
    assert post(w, "/roles/nothing/switch-preview", {"to_binding_id": "b-crm"}).status_code == 404
    assert post(w, "/roles/messaging.email/switch-preview", {"to_binding_id": "nope"}).status_code == 422
    assert post(w, "/consent/carry-over", {"from_binding_id": "b-mail", "to_binding_id": "b-mail-self"}).status_code == 422                  # evidence is required
    r = post(w, "/consent/carry-over", {"from_binding_id": "b-mail", "to_binding_id": "b-mail-self", "evidence_ref": "customers agreed in writing"})
    assert r.status_code == 200 and r.json()["recorded"] is True
    assert post(w, "/consent/carry-over", {"from_binding_id": "b-mail", "to_binding_id": "b-mail-self", "evidence_ref": "customers agreed in writing"}).json()["recorded"] is False
    assert w.svc.consent.carried_over("local", "b-mail", "b-mail-self") is True


# ═══ the W1 routes are the same code ════════════════════════════════════════════════════════════════════
def test_the_w1_routes_still_work_and_are_wrappers_over_the_same_hub(world):
    w = world
    r = post_w1(w, "/standing", standing_body(policy_id="p-w1", recipient_selector="inbound_leads"))
    assert r.status_code == 200 and r.json()["policy"]["state"] == "active" and w.svc.config.standing_policy_id == "p-w1"
    assert w.get(V1 + "/policies/p-w1").json()["policy"]["granted_by"] == "person:local-owner"                  # the generic screen sees what the W1 route wrote
    assert post_w1(w, "/crm-grant", {"binding_id": "b-crm", "grant_id": "g-w1", "max_calls": 7}).json() == {"grant_id": "g-w1", "binding_id": "b-crm"}
    assert w.get(V1 + "/policies/g-w1").json()["policy"]["limits"]["max_calls"] == 7
    assert post_w1(w, "/standing/p-w1/revoke").json()["policy"]["state"] == "revoked"
    assert post_w1(w, "/kill").json() == {"halted": True} and w.get(V1 + "/kill-switch").json()["halted"] is True
    assert post_w1(w, "/reconcile").json() == {"reconciled": {}}
    assert post_w1(w, "/standing/nope/revoke").status_code == 404
    assert w.get("/api/integrations/w1/state").json()["standing"][0]["state"] == "revoked"


def post_w1(w, path, body=None):
    return w.post("/api/integrations/w1" + path, body if body is not None else {})


def test_no_workflow_name_is_in_the_generic_module():
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("ui_api.py", "ui_contract.py"):
        src = open(os.path.join(here, "..", "agentic_os", "integration", name)).read().lower()
        assert "w1" not in src and "lead_pipeline" not in src and "lead-pipeline" not in src, name
