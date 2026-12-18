"""The workflow routes on a HOSTED Projects, through the real app: its route layer, the credentials the server validates, the tenant a run belongs
to, and the month-end correction performed for real against the ERPNext fake of tests/test_payment_correction.py (its own HTTP routes, the real
writer). Nothing here injects who may approve: separation of duties is decided by the people the deployment names (AGENTIC_OS_PEOPLE).

Each test named ``test_B1``/``test_B2`` failed on 1932d0cd (review of PR #1188)."""
from __future__ import annotations

import base64
import json

import pytest

from fastapi.testclient import TestClient

from agentic_os.agent_gateway import agent_tokens as AT
from agentic_os.governed_writes import apps as apps_mod
from agentic_os.governed_writes import payment_correction as PC
from agentic_os.integrations import chatwoot as chatwoot_mod
from agentic_os.integrations import twenty as twenty_mod
from agentic_os.projects_api import SampleProjectionProvider, create_app
from tests.test_agent_gateway_economics import Crm, Desk
from tests.test_governed_writes import AMBIENT
from tests.test_payment_correction import GOOD, Books, csv

T = "payment_correction"
PE = "PAY-1"
OPERATOR = {"Authorization": "Basic " + base64.b64encode(("operator:" + "p" * 32).encode()).decode()}
ADMIN = {"Authorization": "Bearer " + "T" * 40}
APPROVER = {"Authorization": "Bearer " + "A" * 40}            # approver:acme
REQUESTER = {"Authorization": "Bearer " + "R" * 40}           # requester:acme
BETA = {"Authorization": "Bearer " + "B" * 40}                # approver:beta, another tenant that also decides
BETA_REQUESTER = {"Authorization": "Bearer " + "Q" * 40}      # requester:beta
#: robin runs the deployment (operator sign-in AND admin token); sam is the tenant's bookkeeper
PEOPLE = {"robin": ["operator", "admin"], "sam": ["approver:acme"]}
LIMITS = {"acme": {"policy_refs": ["app:erpnext", "app:chatwoot", "app:twenty", "writes:decide", "egress:financial"]},
          "beta": {"policy_refs": ["app:erpnext", "app:chatwoot", "app:twenty", "writes:decide", "egress:financial"]},
          "nomoney": {"policy_refs": ["app:erpnext", "writes:decide"]}}


@pytest.fixture
def hosted(monkeypatch, tmp_path):
    for k in (*AMBIENT, "AGENT_GATEWAY_TOKEN", "AGENT_GATEWAY_MCP", "AGENTIC_OS_OAUTH_DB", PC.ENV_ENABLED, PC.ENV_STATEMENTS, "AGENTIC_OS_PEOPLE",
              "AGENTIC_OS_WORKFLOWS", "PROJECTS_TENANT", "AGENTIC_OS_CONTROL_TOKEN", "OPERATOR_BASIC_AUTH", "AGENTIC_OS_TENANT_TOKENS"):
        monkeypatch.delenv(k, raising=False)

    builds = iter(range(100))

    def build(*, people=PEOPLE, tenant="acme", approvers="acme=" + "A" * 40 + ",beta=" + "B" * 40 + ",nomoney=" + "N" * 40, admin=True):
        root = tmp_path / f"deployment-{next(builds)}"                                 # each build is a deployment of its own
        books = Books()
        monkeypatch.setattr(apps_mod, "writers_from_env", lambda: {"erpnext": books.writer()})
        monkeypatch.setattr(chatwoot_mod, "chatwoot_from_env", Desk)
        monkeypatch.setattr(twenty_mod, "twenty_from_env", Crm)
        statements = root / "statements"
        (statements / tenant).mkdir(parents=True, exist_ok=True)
        (statements / tenant / "bank.csv").write_text(csv(GOOD))
        ui = root / "ui"
        ui.mkdir(parents=True, exist_ok=True)
        (ui / "index.html").write_text("<html></html>")
        env = {"AGENT_GATEWAY_AGENTS_FILE": str(root / "agents.json"), "AGENTIC_OS_PROFILE": "production",
               "AGENTIC_OS_AUTHORITY_DB": str(root / "authority.sqlite"), "AGENTIC_OS_APPROVAL_SECRET": "s" * 48,
               "AGENTIC_OS_REPLAY_DB": str(root / "replay.sqlite"), "AGENTIC_OS_TENANT_LIMITS": json.dumps(LIMITS),
               "AGENTIC_OS_WRITES_DIR": str(root / "writes"), "AGENTIC_OS_APPROVER_TOKENS": approvers,
               "AGENTIC_OS_TENANT_TOKENS": "acme=" + "R" * 40 + ",beta=" + "Q" * 40, "OPERATOR_BASIC_AUTH": "operator:" + "p" * 32,
               "PROJECTS_TENANT": tenant, "PROJECTS_UI_DIR": str(ui), PC.ENV_ENABLED: "1", PC.ENV_STATEMENTS: str(statements)}
        if admin:
            env["AGENTIC_OS_CONTROL_TOKEN"] = "T" * 40
        if people is not None:
            env["AGENTIC_OS_PEOPLE"] = json.dumps(people)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        client = TestClient(create_app(SampleProjectionProvider()), raise_server_exceptions=False)
        agent = {"Authorization": "Bearer " + AT.issue(env["AGENT_GATEWAY_AGENTS_FILE"], "helper", ["erp.read", "economics.read"], minutes=10,
                                                       tenant=tenant, authority_db=env["AGENTIC_OS_AUTHORITY_DB"])}
        return type("H", (), {"client": client, "books": books, "agent": agent})

    return build


def preview(h, who=OPERATOR):
    return h.client.post(f"/api/workflows/templates/{T}/preview", json={"subject_id": PE}, headers=who)


def launch(h, who=OPERATOR):
    p = preview(h).json()
    assert p["can_launch"], p
    return h.client.post("/api/workflows/runs", json={"template_id": T, "subject_id": PE, "digest": p["digest"]}, headers=who)


def decide(h, run, who, approved=True):
    rid = run["stages"][0]["request_id"]
    shown = h.client.get(f"/api/writes/{rid}", headers=APPROVER).json()
    return h.client.post(f"/api/writes/{rid}/decision", headers=who, json={"approved": approved, "digest": shown["digest"], "attested": True})


def untouched(h):
    return h.books.payments[PE]["docstatus"] == 1 and not [n for n, d in h.books.payments.items() if d.get("amended_from")]


# ── B1: who reaches a workflow, and whose runs they are ─────────────────────────
def test_B1_every_workflow_route_has_a_policy_and_refuses_requesters_other_tenants_agents_and_nobody(hosted):
    h = hosted()
    from agentic_os.workflows.routes import ROUTES
    mounted = {f"{m} {r.path}" for r in h.client.app.routes for m in getattr(r, "methods", set())
               if m in ("GET", "POST") and r.path.startswith("/api/workflows/") and "followup" not in r.path}
    assert mounted == set(ROUTES)                                                   # every route, reads included, has its policy
    run = launch(h).json()
    assert run["state"] == "waiting_approval"
    rid = run["run_id"]
    calls = [("get", "/api/workflows/templates", None), ("get", f"/api/workflows/templates/{T}/candidates", None),
             ("get", "/api/workflows/runs", None), ("get", f"/api/workflows/runs/{rid}", None),
             ("post", f"/api/workflows/templates/{T}/preview", {"subject_id": PE}),
             ("post", "/api/workflows/runs", {"template_id": T, "subject_id": PE, "digest": "0" * 64}),
             ("post", f"/api/workflows/runs/{rid}/refresh", {}), ("post", f"/api/workflows/runs/{rid}/cancel", {})]
    for who, allowed in ((REQUESTER, (403,)), (BETA_REQUESTER, (403,)), (BETA, (403, 404)), ({}, (401,)), (h.agent, (401, 403))):
        for method, path, body in calls:
            r = getattr(h.client, method)(path, headers=who, **({"json": body} if body is not None else {}))
            assert r.status_code in allowed, (who, method, path, r.status_code, r.text[:200])
            assert PE not in r.text or method == "post", (who, path)               # nothing of the tenant's books leaks
    assert h.client.get(f"/api/workflows/runs/{rid}", headers=OPERATOR).json()["state"] == "waiting_approval"   # not cancelled by anyone
    assert [x["run_id"] for x in h.client.get("/api/workflows/runs", headers=APPROVER).json()["runs"]] == [rid]


def test_B1_R3_a_requester_credential_cannot_launch_even_with_a_valid_plan(hosted):
    h = hosted()
    p = preview(h, APPROVER).json()                                                 # the tenant's approver may see the plan
    for who in (REQUESTER, BETA_REQUESTER, BETA):
        r = h.client.post("/api/workflows/runs", json={"template_id": T, "subject_id": PE, "digest": p["digest"]}, headers=who)
        assert r.status_code in (403, 404), (who, r.status_code)
    assert h.client.get("/api/workflows/runs", headers=OPERATOR).json()["runs"] == []
    assert h.client.get("/api/writes", headers=APPROVER).json()["requests"] == [] and untouched(h)


def test_B1_another_tenants_approver_does_not_see_or_stop_this_tenants_runs(hosted):
    h = hosted()
    run = launch(h).json()
    assert h.client.get("/api/workflows/runs", headers=BETA).status_code == 404
    assert h.client.post(f"/api/workflows/runs/{run['run_id']}/cancel", json={}, headers=BETA).status_code == 404
    assert h.client.get(f"/api/workflows/runs/{run['run_id']}", headers=APPROVER).json()["state"] == "waiting_approval"


def test_B1_financial_workflows_need_the_financial_data_grant(hosted):
    h = hosted(tenant="nomoney")
    for method, path, body in (("get", f"/api/workflows/templates/{T}/candidates", None),
                               ("post", f"/api/workflows/templates/{T}/preview", {"subject_id": PE}),
                               ("get", "/api/workflows/templates/invoice_recovery/candidates", None),
                               ("get", "/api/workflows/templates/support_escalation/candidates", None)):
        r = getattr(h.client, method)(path, headers=OPERATOR, **({"json": body} if body is not None else {}))
        assert r.status_code == 403 and "financial" in r.text, (path, r.status_code, r.text[:200])


# ── B2: separation of duties compares people ─────────────────────────────────────
def test_B2_R1_one_person_with_two_credentials_cannot_launch_and_approve_a_correction(hosted):
    h = hosted()
    run = launch(h).json()
    assert run["stages"][0]["separation_of_duties"] and untouched(h)
    for who in (OPERATOR, ADMIN):                                                   # robin's two credentials
        r = decide(h, run, who)
        assert r.status_code == 403 and "separation of duties" in r.text, (who, r.text[:300])
    assert untouched(h)
    r = decide(h, run, APPROVER)                                                    # sam: another person
    assert r.status_code == 200 and r.json()["state"] == "executed_verified", r.text[:400]
    assert h.books.payments[PE]["docstatus"] == 2 and h.books.payments[f"{PE}-1"]["docstatus"] == 1
    done = h.client.post(f"/api/workflows/runs/{run['run_id']}/refresh", json={}, headers=OPERATOR).json()
    assert done["state"] == "completed" and done["stages"][0]["result"]["decided_by"] == "approver:acme"
    assert done["stages"][0]["result"]["proposed_by"] == "operator"


def test_B2_R2_no_known_second_person_means_the_correction_cannot_be_launched(hosted):
    for people, approvers, admin in ((None, "acme=" + "A" * 40, True),                       # nobody named: the approver could be robin
                                     ({"robin": ["operator", "admin"]}, "acme=" + "A" * 40, True),   # the approver named by nobody
                                     ({"robin": ["operator"]}, "beta=" + "B" * 40, False)):  # only the operator decides here
        h = hosted(people=people, approvers=approvers, admin=admin)
        p = preview(h).json()
        assert not p["can_launch"] and "second person" in p["blocked"][0], (people, p["blocked"])
        r = h.client.post("/api/workflows/runs", json={"template_id": T, "subject_id": PE, "digest": p["digest"]}, headers=OPERATOR)
        assert r.status_code == 409 and r.json()["detail"]["error"] == "blocked"
    h = hosted()
    row = next(r for r in h.client.get("/api/workflows/templates", headers=OPERATOR).json()["templates"] if r["id"] == T)
    assert row["availability"] == "available" and row["second_approver"]          # a team deployment offers it
    assert preview(h, OPERATOR).json()["can_launch"]                                # sam named: it can


def test_B2_a_person_mapping_that_cannot_be_used_names_nobody(hosted):
    h = hosted(people={"robin": ["operator"], "sam": ["operator"]})                  # one credential, two people
    assert not preview(h).json()["can_launch"]


def test_the_desktop_has_one_person_so_a_correction_is_never_offered_to_launch(tmp_path, monkeypatch):
    """The installed app: every session is local-owner; an operator sign-in stored on the same computer is the same person."""
    from agentic_os.governed_writes.people import another_decider
    for k in ("AGENTIC_OS_PEOPLE", "AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_APPROVER_TOKENS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPERATOR_BASIC_AUTH", "operator:" + "p" * 32)
    assert "second person" in another_decider("local-owner", "local")


def test_B2_the_people_mapping_is_built_on_the_principal_the_server_validated(hosted, monkeypatch):
    """What the release gate relies on: AGENTIC_OS_PEOPLE maps the principals products.principal resolves from validated credentials.
    One person holding two credentials is one person; two people are two; a credential nobody named, or one that does not verify, is
    nobody (fail closed); a mapping that cannot be used names nobody."""
    import json as _json

    from agentic_os.governed_writes import people
    from agentic_os.products import principal as P
    hosted()                                                                         # a hosted deployment's credentials, as configured

    def person(headers, environ=None):
        token = P._SCOPE.set({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]})
        try:
            return P.current_principal(""), people.current_person("")
        finally:
            P._SCOPE.reset(token)

    monkeypatch.setenv(people.ENV, _json.dumps(PEOPLE))                             # robin: operator AND admin; sam: approver:acme
    assert person(OPERATOR) == ("operator", "robin") and person(ADMIN) == ("admin", "robin")
    assert person(APPROVER) == ("approver:acme", "sam")
    assert people.separation_refusal("operator", "admin") and people.separation_refusal("admin", "operator")   # one person, two credentials
    assert people.separation_refusal("operator", "approver:acme") == ""                                          # two people
    assert person(REQUESTER) == ("requester:acme", "") and person(BETA) == ("approver:beta", "")                # named by nobody
    assert person({"Authorization": "Bearer " + "x" * 40}) == (None, "")                                         # does not verify
    assert people.separation_refusal("operator", "approver:beta")                                                # unknown is never "another"
    monkeypatch.setenv(people.ENV, _json.dumps({"robin": ["operator", "admin"], "kim": ["approver:acme"], "Robin ": ["requester:acme"]}))
    assert person(OPERATOR)[1] == person(APPROVER)[1] == ""                          # one person named twice: the mapping names nobody
    monkeypatch.setenv(people.ENV, _json.dumps({"robin": ["operator"], "kim": ["admin"]}))
    assert person(OPERATOR)[1] == "robin" and person(ADMIN)[1] == "kim"            # the same two credentials held by two people
    monkeypatch.delenv(people.ENV)
    assert person(OPERATOR)[1] == person(ADMIN)[1] == people.OWNER                 # default: the deployment's own credentials are one person
    assert person(APPROVER)[1] == ""                                                # and every other credential is nobody known


# ── delta review of fe65adc7 ─────────────────────────────────────────────────────
def test_N1_changing_the_people_after_a_launch_never_lets_the_launcher_approve(hosted, monkeypatch):
    """Robin launches with the operator sign-in, then reassigns the admin token to "kim" and approves with it: refused, because the request
    recorded who robin was when it was proposed. Sam (another person in both mappings) still approves."""
    h = hosted()
    run = launch(h).json()
    monkeypatch.setenv("AGENTIC_OS_PEOPLE", json.dumps({"robin": ["operator"], "kim": ["admin"], "sam": ["approver:acme"]}))
    r = decide(h, run, ADMIN)
    assert r.status_code == 403 and "separation of duties" in r.text, r.text[:300]
    assert untouched(h)
    monkeypatch.setenv("AGENTIC_OS_PEOPLE", json.dumps({"robin": ["operator", "approver:acme"], "sam": ["admin"]}))
    r = decide(h, run, APPROVER)                                                     # the approver token handed to robin after the launch
    assert r.status_code == 403 and "separation of duties" in r.text, r.text[:300]
    assert untouched(h)
    monkeypatch.setenv("AGENTIC_OS_PEOPLE", json.dumps(PEOPLE))
    r = decide(h, run, APPROVER)
    assert r.status_code == 200 and r.json()["state"] == "executed_verified", r.text[:300]

