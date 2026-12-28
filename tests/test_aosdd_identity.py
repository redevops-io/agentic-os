"""AOS-DD operator identity (item 8): the base AuthenticatedPrincipal, issued from a credential through the base control-plane path."""
from __future__ import annotations

import argparse
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from _principals import authn  # noqa: E402
from aosdd_fakes import FakeStack  # noqa: E402
from test_aosdd_runtime import ADM, APP, REF, REQ, TENANT, Env, go, state  # noqa: E402

from agentic_os.integrations.aosdd import cli
from agentic_os.integrations.aosdd.identity import AuthenticationFailed, OperatorAuth
from agentic_os.integrations.aosdd.runtime import RunnerError
from agentic_os.mission.principal import PrincipalIssuer
from agentic_os.mission.runtime import ResumeNotAuthorized
from agentic_os.mission.types import MissionState
from agentic_os.overlays import Principal

TOK_R, TOK_A, TOK_ADMIN = "r" * 40, "a" * 40, "z" * 40


def auth():
    return OperatorAuth(admin_token=TOK_ADMIN, tenant_tokens={TENANT: TOK_R}, approver_tokens={TENANT: TOK_A})


def test_the_base_control_plane_path_issues_the_principal_from_the_credential():
    a = auth()
    r, p, adm = a.authenticate(TOK_R), a.authenticate(TOK_A), a.authenticate(TOK_ADMIN)
    assert (r.id, r.roles, r.tenant, r.method) == (f"requester:{TENANT}", ("requester",), TENANT, "control-token")
    assert (p.id, p.roles, p.tenant) == (f"approver:{TENANT}", ("approver",), TENANT)
    assert (adm.id, adm.roles, adm.tenant) == ("admin", ("admin",), "*")
    for bad in ("", "nope" * 10, TOK_R[:-1]):
        with pytest.raises(AuthenticationFailed):
            a.authenticate(bad)
    with pytest.raises(AuthenticationFailed):                                                       # base ConfigError: two roles sharing a token is refused
        OperatorAuth(tenant_tokens={TENANT: TOK_R}, approver_tokens={TENANT: TOK_R}).authenticate(TOK_R)
    assert os.environ.get("AGENTIC_OS_CONTROL_TOKEN") is None and os.environ.get("AGENTIC_OS_APPROVER_TOKENS") is None      # the process env is left as it was


_TOKEN_KEYS = ("AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_TENANT_TOKENS", "AGENTIC_OS_APPROVER_TOKENS")


class _GuardedEnviron(dict):
    """A process environment that fails the test when a token table, or a token value, is written to it (pytest itself
    writes PYTEST_CURRENT_TEST, which is allowed)."""
    def __setitem__(self, key, value):
        if key in _TOKEN_KEYS or any(t in str(value) for t in (TOK_R, TOK_A, TOK_ADMIN)):
            raise AssertionError(f"os.environ[{key!r}] was written during authentication")
        super().__setitem__(key, value)

    def _refuse(self, *a, **k):
        raise AssertionError("os.environ was bulk-modified during authentication")
    update = setdefault = _refuse


def test_authentication_never_writes_the_process_environment(monkeypatch):
    """The expected tokens reach the base resolver as its own table. Before, they were placed in os.environ for the call,
    where another thread (or a child started meanwhile) could read them."""
    for k in _TOKEN_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(os, "environ", _GuardedEnviron(os.environ))
    a = auth()
    assert a.authenticate(TOK_R).id == f"requester:{TENANT}"
    assert a.authenticate(TOK_A).id == f"approver:{TENANT}"
    assert a.authenticate(TOK_ADMIN).id == "admin"
    with pytest.raises(AuthenticationFailed):
        a.authenticate("nope" * 10)


def test_process_tokens_do_not_widen_an_operator_file(monkeypatch):
    """A token configured in the process environment is not accepted by an operator-file authentication: the file's tables
    replace the environment's, as they did when they were swapped in."""
    other = "q" * 40
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", f"globex={other}")
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "w" * 40)
    a = auth()
    for presented in (other, "w" * 40):
        with pytest.raises(AuthenticationFailed):
            a.authenticate(presented)
    assert a.authenticate(TOK_R).id == f"requester:{TENANT}"


def test_tenant_expiry_still_comes_from_the_process_environment(monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_TENANT_LIMITS", json.dumps({TENANT: {"policy_refs": [], "expires_at": 1}}))
    with pytest.raises(AuthenticationFailed):
        auth().authenticate(TOK_R)
    assert auth().authenticate(TOK_ADMIN).id == "admin"


def test_operator_credentials_file_must_be_private(tmp_path):
    p = tmp_path / "ops.json"
    p.write_text(json.dumps({"schema": "aosdd.operators/1", "requester_tokens": {TENANT: TOK_R}, "approver_tokens": {TENANT: TOK_A}}))
    os.chmod(p, 0o644)
    with pytest.raises(AuthenticationFailed, match="chmod 600"):
        OperatorAuth.from_file(str(p))
    os.chmod(p, 0o600)
    assert OperatorAuth.from_file(str(p)).authenticate(TOK_A).id == f"approver:{TENANT}"


def test_a_free_text_actor_a_plain_principal_or_a_foreign_issuer_is_not_an_identity(tmp_path):
    env = Env(tmp_path)
    r = env.runner()
    foreign = PrincipalIssuer("someone-else").issue(Principal("approver:x", "user", ("approver",), TENANT), method="forged")
    plain = Principal("approver:aosdd-test", "user", ("approver",), TENANT)
    for who in (None, "alice@example", plain, foreign):
        with pytest.raises(RunnerError, match="authenticated operator principal"):
            r.submit("X", REF, principal=who)
    assert r.svc.store.mission_ids() == []
    mid = r.submit("X", REF, principal=REQ)
    for who in (None, "alice", plain, foreign):
        with pytest.raises(RunnerError, match="authenticated operator principal"):
            r.approve_plan(mid, r.plan(mid)["plan_sha256"], principal=who)
    assert env.stack.writes() == [] and state(r, mid) is MissionState.WAITING_HUMAN


def test_roles_decide_who_may_do_what(tmp_path):
    env = Env(tmp_path)
    r = env.runner()
    with pytest.raises(RunnerError, match="may not submit"):
        r.submit("ROLE", REF, principal=APP)                                                          # an approver does not start missions
    mid = r.submit("ROLE", REF, principal=REQ)
    with pytest.raises(RunnerError, match="may not approve"):
        r.approve_plan(mid, r.plan(mid)["plan_sha256"], principal=REQ)                               # a requester does not approve its own plan
    with pytest.raises(RunnerError, match="may not revoke"):
        r.revoke(mid, "nope", principal=REQ)
    other = authn("approver:other-tenant", tenant="other-tenant", roles=("approver",))
    with pytest.raises(RunnerError, match="another tenant"):
        r.approve_plan(mid, r.plan(mid)["plan_sha256"], principal=other)
    assert env.stack.writes() == []
    r.approve_plan(mid, r.plan(mid)["plan_sha256"], principal=ADM)                                   # the all-tenant admin may
    assert state(r, mid) is MissionState.SUCCEEDED


def test_approval_and_resume_records_carry_the_principal_not_a_name(tmp_path):
    env = Env(tmp_path)
    env.stack.crash("lago", "PUT", "/api/v1/invoices", after_effect=False)
    r = env.runner()
    mid = r.submit("REC", REF, principal=REQ)
    from aosdd_fakes import Crash
    with pytest.raises(Crash):
        r.approve_plan(mid, r.plan(mid)["plan_sha256"], principal=APP)
    r2 = env.runner()
    r2.resume(mid, principal=REQ, reason="restart after the crash")
    ev = r2.svc.store.for_mission(mid)
    appr = [e.payload for e in ev if e.type == "ApprovalGranted"][0]
    assert appr["principal"]["id"] == APP.id and appr["principal"]["method"] == "test-login" and "proof" not in json.dumps(appr)
    plan_ok = [e.payload for e in ev if e.type == "AosddPlanApproved"][0]
    assert plan_ok["claims"]["principal"]["id"] == APP.id and plan_ok["claims"]["approver"] == APP.id
    res = [e.payload for e in ev if e.type == "AosddResumeRequested"][0]
    assert res["principal"]["id"] == REQ.id
    assert [e.payload["principal"]["id"] for e in ev if e.type == "ReplayAuthorized"] == [REQ.id]


def test_a_different_principal_cannot_resume_on_anothers_grant(tmp_path):
    env = Env(tmp_path)
    env.stack.crash("lago", "PUT", "/api/v1/invoices", after_effect=False)
    r = env.runner()
    mid = r.submit("OWN", REF, principal=REQ)
    from aosdd_fakes import Crash
    with pytest.raises(Crash):
        r.approve_plan(mid, r.plan(mid)["plan_sha256"], principal=APP)
    r2 = env.runner()
    r2.attach(mid)
    assert mid in r2.rt._reconstructed
    n = len(env.stack.calls)
    with pytest.raises(ResumeNotAuthorized):
        r2.rt.run(mid, principal=REQ)                                                                # no resume grant yet: a rebuilt mission is read-only
    r2.resume(mid, principal=REQ, reason="requester resumes")                                        # REQ obtains the grant (and the mission continues to its next park)
    other = authn("requester:aosdd-test", tenant=TENANT, roles=("requester",))                         # same id, new issue: still REQ's identity
    r3 = env.runner()
    r3.attach(mid)
    r3.rt.grant_resume(mid, principal=REQ, ceiling=__import__("agentic_os.integrations.aosdd.identity", fromlist=["x"]).RoleCeiling(), scope=TENANT)
    with pytest.raises(ResumeNotAuthorized, match="another principal"):
        r3.rt.run(mid, principal=ADM)                                                                # a different principal does not ride on REQ's grant
    r3._live.add(mid)
    with pytest.raises(ResumeNotAuthorized, match="another principal"):
        r3.resume(mid, principal=ADM, reason="admin tries to use the requester's grant")
    assert len(env.stack.calls) >= n


def test_the_cli_authenticates_a_credential_and_has_no_actor_option(tmp_path):
    opsf = tmp_path / "operators.json"
    opsf.write_text(json.dumps({"schema": "aosdd.operators/1", "requester_tokens": {TENANT: TOK_R}, "approver_tokens": {TENANT: TOK_A}}))
    os.chmod(opsf, 0o600)
    tokf = tmp_path / "token"
    tokf.write_text(TOK_A + "\n")
    os.chmod(tokf, 0o600)
    ns = argparse.Namespace(operator_auth=str(opsf), operator_token_file=str(tokf))
    assert cli.operator(ns).id == f"approver:{TENANT}"
    os.chmod(tokf, 0o644)
    with pytest.raises(AuthenticationFailed, match="chmod 600"):
        cli.operator(ns)
    os.chmod(tokf, 0o600)
    tokf.write_text("wrong" * 10)
    with pytest.raises(AuthenticationFailed):
        cli.operator(ns)
    with pytest.raises(AuthenticationFailed, match="--operator-auth"):
        cli.operator(argparse.Namespace(operator_auth=None, operator_token_file=None))
    for argv in (["--state", str(tmp_path), "approve", "--mission", "m", "--plan-sha256", "h", "--actor", "alice"],
                 ["--state", str(tmp_path), "resume", "--mission", "m", "--actor", "alice"]):
        with pytest.raises(SystemExit):
            cli.main(argv)                                                                          # free-text --actor is not accepted anywhere
