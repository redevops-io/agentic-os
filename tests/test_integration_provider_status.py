"""Integration phase I-3: provider onboarding and status (data and routes).

FIXTURE-TESTED. Connectivity checks are in-test fakes; nothing is sent, no network is used, no provider account exists. Secrets are assembled
at run time and checked for absence from every answer.
"""
from __future__ import annotations

import json
import secrets as pysecrets

import pytest

from agentic_os.integration import provider_status_route as route
from agentic_os.integration.bindings import BindingStore
from agentic_os.integration.provider_status import (
    CLASS_RANK, FallbackRefused, PaidConnectivityAuthorization, ProbeResult, ProviderStatusService, SetupNeeded, is_metered_connectivity,
)
from runtime_contracts.integration import ConnectivityBinding, ConnectivityMode, Environment, HolderKind

T = "acme"
SECRET = "tok-" + pysecrets.token_hex(12)          # a throwaway value that must never appear in any answer


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


class Secrets:
    def __init__(self, held=()):
        self.held = {r: SECRET for r in held}

    def get(self, ref):
        return self.held.get(ref)


def binding(bid, provider="telegram", mode=ConnectivityMode.DIRECT, env=Environment.PRODUCTION, **kw):
    base = dict(binding_id=bid, tenant=T, provider=provider, mode=mode, credential_ref=f"ref/{bid}", environment=env,
                holder_kind=HolderKind.MANAGED_SERVICE if mode is ConnectivityMode.MANAGED else HolderKind.CUSTOMER, holder_id="holder-1")
    base.update(kw)
    return ConnectivityBinding(**base)


def ok(source="production", **kw):
    return ProbeResult("ok", source, **kw)


class Fx:
    def __init__(self, tmp, probes=None, held=("ref/b1",), **kw):
        self.clock = Clock()
        self.bindings = BindingStore(str(tmp / "b.db"), clock=self.clock)
        self.secrets = Secrets(held)
        self.svc = ProviderStatusService(str(tmp / "s.db"), self.bindings, self.secrets, probes=probes, clock=self.clock, **kw)

    def put(self, b):
        self.bindings.put(b, actor="owner")
        return b

    def codes(self, bid="b1"):
        return [n["code"] for n in self.svc.status(T, bid)["setup"]["needed"]]


# ── the catalog ──────────────────────────────────────────────────────────────────────────────────────
def test_the_catalog_says_what_each_provider_needs_before_any_connection_exists(tmp_path):
    f = Fx(tmp_path)
    cat = {p["provider"]: p for p in f.svc.catalog()}
    assert {"whatsapp_business", "messenger", "instagram", "telegram", "gmail", "stripe", "hubspot"} <= set(cat)
    wa = cat["whatsapp_business"]
    assert {a["id"] for a in wa["approvals"]} == {"business_verification", "template_approval", "payment_method"}
    assert wa["sandbox"]["available"] is True and "chat.message.send" in wa["operations"] and wa["environments"] == ["production", "sandbox"]
    assert all(set(p["connectivity_modes"]) == {"direct", "self_hosted", "managed"} for p in cat.values())      # none preferred, none left out
    assert cat["telegram"]["approvals"] == [] and cat["messenger"]["required_scopes"] == ["pages_messaging"]
    assert all(p["has_connectivity_check"] is False for p in cat.values())                                    # none is registered here: said plainly
    json.dumps(cat)


# ── credentials, checks, honesty ─────────────────────────────────────────────────────────────────────
def test_a_missing_credential_is_a_setup_task_and_a_value_is_never_returned(tmp_path):
    f = Fx(tmp_path, held=())
    f.put(binding("b1"))
    st = f.svc.status(T, "b1")
    assert st["credentials"]["present"] is False and st["setup"]["state"] == "setup_needed" and "credential_missing" in f.codes()
    held = Fx(tmp_path / "x", held=("ref/b1",))
    held.put(binding("b1"))
    st2 = held.svc.status(T, "b1")
    assert st2["credentials"]["present"] is True and "credential_missing" not in held.codes()
    assert SECRET not in json.dumps(st2) and SECRET not in json.dumps(held.svc.catalog())


def test_without_a_registered_check_the_product_says_it_cannot_confirm_the_connection(tmp_path):
    f = Fx(tmp_path)
    f.put(binding("b1"))
    needed = {n["code"]: n for n in f.svc.status(T, "b1")["setup"]["needed"]}
    assert needed["no_connectivity_check_available"]["state"] == "unknown"
    assert f.svc.status(T, "b1")["setup"]["ready_for"] == {"sandbox": False, "production": False}      # unconfirmed is not ready


def test_a_registered_check_must_be_run_and_a_simulator_is_not_evidence_for_a_real_account(tmp_path):
    f = Fx(tmp_path, probes={"telegram": lambda b, secret: ok("simulator")})
    f.put(binding("b1"))
    assert "connectivity_not_checked" in f.codes()
    st = f.svc.check(T, "b1", actor="owner")
    assert st["connectivity"]["status"] == "ok" and st["connectivity"]["source"] == "simulator" and st["connectivity"]["evidence_for_this_binding"] is False
    assert "connectivity_unverified_against_real_service" in f.codes() and st["setup"]["state"] == "setup_needed"
    assert st["capability_class"]["overall"] == "fixture-tested"                                      # a passing simulator promotes nothing


def test_a_real_production_check_makes_a_provider_without_approvals_ready(tmp_path):
    f = Fx(tmp_path, probes={"telegram": lambda b, secret: ok("production")})
    f.put(binding("b1"))
    st = f.svc.check(T, "b1", actor="owner")
    assert st["connectivity"]["evidence_for_this_binding"] is True and st["setup"] == {"state": "ready", "ready_for": {"sandbox": True, "production": True}, "needed": []}
    assert st["capability_class"]["overall"] == "fixture-tested"                                      # readiness is not promotion: the class is read from recorded runs only


def test_a_sandbox_check_is_evidence_for_a_sandbox_binding_but_not_a_production_one(tmp_path):
    f = Fx(tmp_path, held=("ref/b1", "ref/b2"), probes={"telegram": lambda b, secret: ok("provider_sandbox")})
    f.put(binding("b1", env=Environment.SANDBOX))
    f.put(binding("b2", env=Environment.PRODUCTION))
    assert f.svc.check(T, "b1", actor="owner")["setup"]["state"] == "ready"
    assert f.svc.check(T, "b2", actor="owner")["setup"]["state"] == "setup_needed"


def test_a_failed_check_is_reported_and_never_echoes_the_credential(tmp_path):
    def boom(b, secret):
        raise RuntimeError(f"401 for token {secret}")

    f = Fx(tmp_path, probes={"telegram": boom})
    f.put(binding("b1"))
    st = f.svc.check(T, "b1", actor="owner")
    assert st["connectivity"]["status"] == "failed" and "connectivity_failed" in f.codes()
    assert SECRET not in json.dumps(st) and "[redacted]" in st["connectivity"]["detail"]
    f2 = Fx(tmp_path / "u", probes={"telegram": lambda b, s: ProbeResult("unreachable", "real_service", "timeout")})
    f2.put(binding("b1"))
    f2.svc.check(T, "b1", actor="owner")
    assert "connectivity_unreachable" in f2.codes()


def test_no_check_runs_without_a_credential(tmp_path):
    calls = []
    f = Fx(tmp_path, held=(), probes={"telegram": lambda b, s: calls.append(1) or ok()})
    f.put(binding("b1"))
    st = f.svc.check(T, "b1", actor="owner")
    assert calls == [] and st["connectivity"]["status"] == "not_run" and "credential_missing" in f.codes()


def test_a_check_goes_stale_when_the_connection_changes(tmp_path):
    f = Fx(tmp_path, held=("ref/b1", "ref/rot"), probes={"telegram": lambda b, s: ok("production")})
    f.put(binding("b1"))
    assert f.svc.check(T, "b1", actor="owner")["setup"]["state"] == "ready"
    f.put(binding("b1", credential_ref="ref/rot"))                       # a new credential reference: the earlier check said nothing about it
    st = f.svc.status(T, "b1")
    assert st["connectivity"]["stale"] is True and "connectivity_not_checked" in f.codes() and st["setup"]["state"] == "setup_needed"


# ── scopes, approvals, account verification ──────────────────────────────────────────────────────────
def test_scopes_missing_unverified_and_granted(tmp_path):
    f = Fx(tmp_path, probes={"messenger": lambda b, s: ok("production", granted_scopes=())})
    f.put(binding("b1", "messenger"))
    st = f.svc.check(T, "b1", actor="owner")
    assert st["scopes"]["required"] == ["pages_messaging"] and st["scopes"]["missing"] == ["pages_messaging"] and "scope_missing:pages_messaging" in f.codes()
    g = Fx(tmp_path / "g", probes={"messenger": lambda b, s: ok("production", granted_scopes=("pages_messaging", "other"))})
    g.put(binding("b1", "messenger"))
    st = g.svc.check(T, "b1", actor="owner")
    assert st["scopes"]["missing"] == [] and st["scopes"]["granted"] == ["pages_messaging", "other"] and st["setup"]["state"] == "ready"
    u = Fx(tmp_path / "u", probes={"messenger": lambda b, s: ok("production")})
    u.put(binding("b1", "messenger"))
    u.svc.check(T, "b1", actor="owner")
    assert "scopes_unverified" in u.codes()


def test_provider_approvals_block_production_and_the_owner_can_attest_them(tmp_path):
    f = Fx(tmp_path, probes={"whatsapp_business": lambda b, s: ok("production", account_verification="unverified")})
    f.put(binding("b1", "whatsapp_business"))
    st = f.svc.check(T, "b1", actor="owner")
    assert {"approval:business_verification", "approval:payment_method"} <= set(f.codes()) and "approval:template_approval" not in f.codes()   # per template: informational
    by = {a["id"]: a for a in st["approvals"]}
    assert by["business_verification"]["state"] == "not_started" and by["template_approval"]["state"] == "conditional" and st["account"]["verification"] == "unverified"
    f.svc.attest(T, "b1", "business_verification", "pending", actor="owner", evidence_ref="ticket-1")
    n = {x["code"]: x for x in f.svc.status(T, "b1")["setup"]["needed"]}
    assert n["approval:business_verification"]["state"] == "pending" and n["approval:business_verification"]["who_can_act"] == "provider_review"
    f.svc.attest(T, "b1", "business_verification", "done", actor="owner", evidence_ref="ticket-1")
    f.svc.attest(T, "b1", "payment_method", "done", actor="owner")
    st = f.svc.status(T, "b1")
    assert st["setup"]["state"] == "ready" and {a["id"]: a["source"] for a in st["approvals"]}["business_verification"] == "owner_attested"
    assert [a for a in st["approvals"] if a["id"] == "business_verification"][0]["evidence_ref"] == "ticket-1"


def test_a_connection_check_can_confirm_an_approval_and_wins_over_an_older_statement(tmp_path):
    f = Fx(tmp_path, probes={"whatsapp_business": lambda b, s: ok("production", approvals={"business_verification": "done", "payment_method": "done"})})
    f.put(binding("b1", "whatsapp_business"))
    f.svc.attest(T, "b1", "business_verification", "rejected", actor="owner")
    f.clock.t += 60
    st = f.svc.check(T, "b1", actor="owner")
    assert {a["id"]: (a["state"], a["source"]) for a in st["approvals"]}["business_verification"] == ("done", "connection_check") and st["setup"]["state"] == "ready"


def test_the_sandbox_needs_less_than_production(tmp_path):
    f = Fx(tmp_path, probes={"whatsapp_business": lambda b, s: ok("provider_sandbox")})
    f.put(binding("b1", "whatsapp_business", env=Environment.SANDBOX))
    st = f.svc.check(T, "b1", actor="owner")
    assert st["setup"]["ready_for"] == {"sandbox": True, "production": False} and st["setup"]["state"] == "ready"
    assert st["environment"]["binding"] == "sandbox" and st["environment"]["sandbox_available"] is True


def test_an_unknown_approval_or_state_is_refused(tmp_path):
    f = Fx(tmp_path)
    f.put(binding("b1", "whatsapp_business"))
    with pytest.raises(ValueError):
        f.svc.attest(T, "b1", "made_up", "done", actor="owner")
    with pytest.raises(ValueError):
        f.svc.attest(T, "b1", "business_verification", "great", actor="owner")
    with pytest.raises(KeyError):
        f.svc.attest(T, "nope", "business_verification", "done", actor="owner")


def test_a_provider_with_no_recorded_policy_is_setup_needed_not_ready(tmp_path):
    f = Fx(tmp_path, probes={"acme_crm": lambda b, s: ok("production")})
    f.put(binding("b1", "acme_crm"))
    st = f.svc.check(T, "b1", actor="owner")
    assert "provider_policy_missing" in f.codes() and st["operations"] == [] and st["capability_class"]["overall"] == "none-recorded"


# ── modes: none preferred, none assumed ──────────────────────────────────────────────────────────────
def test_every_mode_renders_and_a_managed_one_is_just_a_value(tmp_path):
    f = Fx(tmp_path, held=("ref/d", "ref/s", "ref/m"), probes={"telegram": lambda b, s: ok("production")})
    f.put(binding("d", mode=ConnectivityMode.DIRECT))
    f.put(binding("s", mode=ConnectivityMode.SELF_HOSTED, base_url="http://localhost:8081"))
    f.put(binding("m", mode=ConnectivityMode.MANAGED))
    for b in "dsm":
        f.svc.check(T, b, actor="owner")
    sts = {s["binding"]["binding_id"]: s for s in f.svc.statuses(T)}
    assert {k: v["binding"]["connectivity_mode"] for k, v in sts.items()} == {"d": "direct", "s": "self_hosted", "m": "managed"}
    assert sts["d"]["setup"]["state"] == sts["s"]["setup"]["state"] == "ready"
    assert [n["code"] for n in sts["m"]["setup"]["needed"]] == ["metering_terms_missing"]                  # metered by someone, terms not recorded
    assert sts["m"]["costs"]["connectivity"] == {"metered": True, "mode": "managed", "cost_model_ref": None}
    assert sts["d"]["costs"]["connectivity"]["metered"] is False and sts["s"]["costs"]["connectivity"]["metered"] is False
    f.put(binding("m", mode=ConnectivityMode.MANAGED, cost_model_ref="terms/m-1"))
    f.svc.check(T, "m", actor="owner")
    assert f.svc.status(T, "m")["setup"]["state"] == "ready"
    assert "vendor" not in json.dumps(sts).lower()


# ── operations, costs, class ─────────────────────────────────────────────────────────────────────────
def test_operations_costs_and_eligibility(tmp_path):
    f = Fx(tmp_path)
    f.put(binding("b1", "whatsapp_business"))
    st = f.svc.status(T, "b1")
    send = next(o for o in st["operations"] if o["operation"] == "chat.message.send")
    assert send["tier"] == 3 and send["write"] is True and send["approval"] == "required" and send["standing_eligible"] is True and send["verified_in_registry"] is True
    assert st["costs"]["provider_fees"]["metered_by"] == "provider" and {"name": "utility", "cost_minor": 0} in st["costs"]["provider_fees"]["template_classes"]
    assert "not carried" in st["costs"]["provider_fees"]["note"]
    g = Fx(tmp_path / "g", held=("ref/g", "ref/s"))
    g.put(binding("g", "gmail"))
    ops = {o["operation"]: o for o in g.svc.status(T, "g")["operations"]}
    assert ops["email.message.read"]["standing_eligible"] is False and ops["email.message.send"]["standing_eligible"] is True
    g.put(binding("s", "stripe"))
    refund = next(o for o in g.svc.status(T, "s")["operations"] if o["operation"] == "billing.refund.execute")
    assert refund["approval"] == "mandatory" and refund["standing_eligible"] is False


def test_the_capability_class_is_read_from_the_status_file_only(tmp_path):
    f = Fx(tmp_path)
    f.put(binding("b1", "whatsapp_business"))
    c = f.svc.status(T, "b1")["capability_class"]
    assert c["overall"] == "fixture-tested" and c["source"] == "integration_status.yaml" and {a["aspect"] for a in c["aspects"]} >= {"provider_policy", "webhook.ingress"}
    items = [{"provider": "whatsapp_business", "aspect": "provider_policy", "class": "provider-sandbox-tested"}]
    assert Fx(tmp_path / "i", status_items=items).svc._class("whatsapp_business")["overall"] == "provider-sandbox-tested"
    mixed = items + [{"provider": "whatsapp_business", "aspect": "send", "class": "fixture-tested"}]
    assert Fx(tmp_path / "j", status_items=mixed).svc._class("whatsapp_business")["overall"] == "fixture-tested"          # the weakest aspect
    assert list(CLASS_RANK) == ["fixture-tested", "real-service-tested", "provider-sandbox-tested", "production-verified"]


def test_the_status_lists_the_standing_authorizations_on_the_connection(tmp_path):
    from tests.test_integration_standing_authorization import World, Clock as WClock
    w = World(tmp_path, WClock())
    w.register()
    svc = ProviderStatusService(str(tmp_path / "s.db"), w.bindings, Secrets(("ref/b-direct",)), standing=w.standing, clock=w.clock)
    auth = svc.status(T, "b-direct")["standing_authorizations"]
    assert [a["policy_id"] for a in auth] == ["p1"] and auth[0]["state"] == "active"


# ── no automatic fallback to paid connectivity ───────────────────────────────────────────────────────
def two(tmp_path, *, mode_to=ConnectivityMode.MANAGED, probes=None, to_ready=True):
    f = Fx(tmp_path, held=("ref/b1", "ref/b2"), probes=probes or {"telegram": lambda b, s: ok("production")})
    f.put(binding("b1"))                                                                    # the requested one: no check run -> not ready
    f.put(binding("b2", mode=mode_to, cost_model_ref="terms/m-1" if mode_to is ConnectivityMode.MANAGED else ""))
    if to_ready:
        f.svc.check(T, "b2", actor="owner")
    return f


def auth(**kw):
    base = dict(authorization_id="a1", tenant=T, from_binding_id="b1", to_binding_id="b2", cost_cap_minor=100, currency="USD",
                expires_at="2027-02-01T00:00:00Z", authorized_by="owner")
    base.update(kw)
    return PaidConnectivityAuthorization(**base)


def test_a_ready_binding_is_used_as_asked_and_nothing_else_is_tried(tmp_path):
    f = two(tmp_path)
    f.svc.check(T, "b1", actor="owner")
    assert f.svc.resolve_for_use(T, "b1") == {"binding_id": "b1", "via": "requested", "authorization_id": None}


def test_a_binding_that_is_not_ready_never_falls_back_on_its_own(tmp_path):
    f = two(tmp_path)                                                                       # b2 (managed) is ready and available; b1 is not
    with pytest.raises(SetupNeeded) as e:
        f.svc.resolve_for_use(T, "b1")
    assert e.value.binding_id == "b1" and "connectivity_not_checked" in [n["code"] for n in e.value.needed]


def test_a_metered_fallback_needs_an_explicit_authorization_naming_both_connections(tmp_path):
    f = two(tmp_path)
    assert is_metered_connectivity(f.bindings.get(T, "b2"))
    with pytest.raises(FallbackRefused) as e:
        f.svc.resolve_for_use(T, "b1", fallback_binding_id="b2")
    assert e.value.code == "paid_fallback_not_authorized"
    f.svc.authorize_paid_fallback(auth())
    r = f.svc.resolve_for_use(T, "b1", fallback_binding_id="b2", authorization_id="a1", use_id="u1", estimated_cost_minor=30)
    assert r == {"binding_id": "b2", "via": "authorized_fallback", "authorization_id": "a1"}
    with pytest.raises(FallbackRefused) as e2:                                              # an authorization for another pair is not this one
        f.svc.authorize_paid_fallback(auth(authorization_id="a2", from_binding_id="b2", to_binding_id="b1"))
        f.svc.resolve_for_use(T, "b1", fallback_binding_id="b2", authorization_id="a2", use_id="u2")
    assert e2.value.code == "authorization_mismatch"


def test_an_authorization_expires_can_be_revoked_and_has_a_cost_cap_that_is_not_double_charged(tmp_path):
    f = two(tmp_path)
    f.svc.authorize_paid_fallback(auth(cost_cap_minor=100))
    use = lambda uid, cost: f.svc.resolve_for_use(T, "b1", fallback_binding_id="b2", authorization_id="a1", use_id=uid, estimated_cost_minor=cost)
    assert use("u1", 60)["via"] == "authorized_fallback"
    assert use("u1", 60)["via"] == "authorized_fallback"                                    # a retry of the same use is not charged twice
    with pytest.raises(FallbackRefused) as e:
        use("u2", 60)                                                                       # 60 + 60 > 100
    assert e.value.code == "cost_cap_exceeded"
    assert use("u3", 40)["via"] == "authorized_fallback"
    f.svc.revoke_paid_fallback(T, "a1", actor="owner")
    with pytest.raises(FallbackRefused) as e:
        use("u4", 0)
    assert e.value.code == "authorization_revoked"
    f.svc.authorize_paid_fallback(auth(authorization_id="a3", expires_at="2027-01-16T00:00:00Z"))
    f.clock.t += 2 * 24 * 3600
    with pytest.raises(FallbackRefused) as e:
        f.svc.resolve_for_use(T, "b1", fallback_binding_id="b2", authorization_id="a3", use_id="u5")
    assert e.value.code == "authorization_expired"


def test_an_authorization_cannot_make_a_fallback_that_is_itself_not_ready(tmp_path):
    f = two(tmp_path, to_ready=False)
    f.svc.authorize_paid_fallback(auth())
    with pytest.raises(SetupNeeded) as e:
        f.svc.resolve_for_use(T, "b1", fallback_binding_id="b2", authorization_id="a1", use_id="u1", estimated_cost_minor=10)
    assert e.value.binding_id == "b2"
    assert f.svc._db.conn().execute("SELECT COUNT(*) FROM paid_uses").fetchone()[0] == 0     # nothing was charged for a fallback that did not happen


def test_a_named_unmetered_fallback_needs_no_authorization_but_is_still_named_by_the_caller(tmp_path):
    f = two(tmp_path, mode_to=ConnectivityMode.SELF_HOSTED)
    assert f.svc.resolve_for_use(T, "b1", fallback_binding_id="b2")["via"] == "named_fallback"
    with pytest.raises(FallbackRefused):
        f.svc.resolve_for_use(T, "b1", fallback_binding_id="b1")


# ── the routes ───────────────────────────────────────────────────────────────────────────────────────
def test_the_pure_route_handler(tmp_path):
    f = Fx(tmp_path, probes={"whatsapp_business": lambda b, s: ok("production")})
    f.put(binding("b1", "whatsapp_business"))
    h = lambda m, p, q=None, b=None: route.handle(f.svc, m, p, q or {"tenant": T}, b)
    assert h("GET", "/api/integrations/providers").status == 200
    assert [s["binding"]["binding_id"] for s in h("GET", "/api/integrations/bindings").body["bindings"]] == ["b1"]
    assert h("GET", "/api/integrations/bindings/b1/status").body["schema"] == "aos.provider-status/v1"
    assert h("POST", "/api/integrations/bindings/b1/check").body["connectivity"]["status"] == "ok"
    r = h("POST", "/api/integrations/bindings/b1/attestations", b={"item": "business_verification", "state": "done", "evidence_ref": "t-1"})
    assert r.status == 200 and {a["id"]: a["state"] for a in r.body["approvals"]}["business_verification"] == "done"
    assert h("POST", "/api/integrations/bindings/b1/attestations", b={"item": "business_verification", "state": "great"}).status == 400
    assert h("POST", "/api/integrations/bindings/b1/attestations", b={"item": "nope", "state": "done"}).status == 400
    assert h("GET", "/api/integrations/bindings/missing/status").status == 404
    assert h("GET", "/api/integrations/bindings/b1/status", q={"tenant": "other"}).status == 404          # another tenant's connection is not visible
    assert h("DELETE", "/api/integrations/bindings/b1/status").status == 405
    assert h("GET", "/api/other").status == 404
    assert SECRET not in json.dumps([h("GET", "/api/integrations/bindings").body, h("GET", "/api/integrations/providers").body])


def _client(tmp_path, monkeypatch, enabled=True, token="t-" + pysecrets.token_hex(8)):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", token)
    app = FastAPI()
    env = {"AGENTIC_OS_STATE_DIR": str(tmp_path / "state"), "AGENTIC_OS_BINDINGS_DB": str(tmp_path / "state" / "b.db"), "MY_CRED_VAR": SECRET}
    if enabled:
        env["AGENTIC_OS_INTEGRATIONS_STATUS"] = "1"
    svc = route.install_from_env(app, env, probes={"telegram": lambda b, s: ok("production")})
    return app, svc, TestClient(app), token


def test_the_routes_are_opt_in_and_behind_the_control_token(tmp_path, monkeypatch):
    app, svc, client, token = _client(tmp_path, monkeypatch, enabled=False)
    assert svc is None and client.get("/api/integrations/providers").status_code == 404
    app, svc, client, token = _client(tmp_path, monkeypatch)
    assert svc is not None
    for m, p in (("get", "/api/integrations/providers"), ("get", "/api/integrations/bindings"), ("post", "/api/integrations/bindings/x/check")):
        assert getattr(client, m)(p).status_code == 401
        assert getattr(client, m)(p, headers={"Authorization": "Bearer wrong"}).status_code == 401
    monkeypatch.delenv("AGENTIC_OS_CONTROL_TOKEN")
    assert client.get("/api/integrations/providers", headers={"Authorization": f"Bearer {token}"}).status_code == 503


def test_the_routes_end_to_end_with_a_credential_reference_in_the_environment(tmp_path, monkeypatch):
    app, svc, client, token = _client(tmp_path, monkeypatch)
    svc.bindings.put(binding("b1", credential_ref="MY_CRED_VAR"), actor="owner")
    hdr = {"Authorization": f"Bearer {token}"}
    r = client.get(f"/api/integrations/bindings/b1/status?tenant={T}", headers=hdr)
    assert r.status_code == 200 and r.json()["credentials"]["present"] is True and SECRET not in r.text
    r = client.post(f"/api/integrations/bindings/b1/check?tenant={T}", headers=hdr)
    assert r.json()["setup"]["state"] == "ready" and SECRET not in r.text
    r = client.post(f"/api/integrations/bindings/b1/attestations?tenant={T}", headers=hdr, json={"item": "x", "state": "done"})
    assert r.status_code == 400
    assert client.post(f"/api/integrations/bindings/b1/attestations?tenant={T}", headers=hdr, content=b"{not json").status_code == 400
    assert client.get("/api/integrations/bindings/ghost/status", headers=hdr).status_code == 404
