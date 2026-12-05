"""The principal a governed-write decision carries says HOW the caller was identified: only a live session is ``projects-sign-in`` (a signed-in
person). A bearer token, HTTP Basic or a declared single owner never is. Deciding itself (who may decide, the digest, the approval) does not depend
on the label, so decisions made with a token keep working as before."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentic_os.governed_writes.routes import make_router
from agentic_os.mission.principal import default_issuer, is_person, may_refund_retry
from agentic_os.products import principal as products_principal

DIGEST = "a" * 64


class Spy:
    def __init__(self):
        self.seen = []

    def reach(self, principal, tenant):
        return tenant

    def decide(self, request_id, *, approve, digest, approver, tenant, attested, principal):
        self.seen.append(principal)
        return {"state": "decided", "approver": approver}


def decide(how, who="approver:acme"):
    spy = Spy()
    app = FastAPI()
    app.include_router(make_router(spy, lambda: who, (lambda: how) if how is not None else None))
    r = TestClient(app).post("/api/writes/req_0001/decision", json={"approved": True, "digest": DIGEST})
    return r, spy


@pytest.mark.parametrize("how,method,person", [("session", "projects-sign-in", True), ("bearer", "control-token", False),
                                                ("basic", "basic-auth", False), ("single-owner", "single-owner", False),
                                                ("", "unverified", False), (None, "unverified", False)])
def test_only_a_session_is_labelled_a_signed_in_person(how, method, person):
    r, spy = decide(how)
    assert r.status_code == 200 and r.json()["approver"] == "approver:acme"            # the decision itself goes through, whatever the label
    (p,) = spy.seen
    assert p.method == method and is_person(p) is person and default_issuer().verify(p)


def test_a_bearer_admin_or_approver_token_is_not_a_person_and_a_requester_cannot_refund():
    for who in ("admin", "approver:acme"):
        (p,) = decide("bearer", who)[1].seen
        assert not is_person(p)
    (p,) = decide("session", "approver:acme")[1].seen
    assert is_person(p) and may_refund_retry(p)


def scope(headers=(), session=False):
    out = {"type": "http", "headers": list(headers)}
    if session:
        out[products_principal.SESSION_SCOPE_KEY] = object()
    return out


def test_the_identification_is_read_from_the_request_not_from_the_name(monkeypatch):
    import agentic_os.mission.control_auth as control_auth
    cases = [(scope(session=True), "session"), (scope(), ""), (scope(), "single-owner")]
    for sc, want in cases[:2]:
        tok = products_principal._SCOPE.set(sc)
        try:
            assert products_principal.current_identification() == want
        finally:
            products_principal._SCOPE.reset(tok)
    tok = products_principal._SCOPE.set(scope())
    try:
        assert products_principal.current_identification("owner") == "single-owner"
    finally:
        products_principal._SCOPE.reset(tok)
    monkeypatch.setattr(control_auth, "bearer_of", lambda auth: auth.startswith("Bearer "))
    monkeypatch.setattr(control_auth, "resolve_caller", lambda auth: type("C", (), {"role": "approver", "tenant": "acme"})())
    tok = products_principal._SCOPE.set(scope([(b"authorization", b"Bearer secret-token")]))
    try:
        assert products_principal.current_identification() == "bearer"                    # a token never reads as a session
        assert products_principal.current_principal() == "approver:acme"
    finally:
        products_principal._SCOPE.reset(tok)
    tok = products_principal._SCOPE.set(scope([(b"authorization", b"Bearer secret-token")], session=True))
    try:
        assert products_principal.current_identification() == "session"                  # the gate's own session is the one signed-in case
    finally:
        products_principal._SCOPE.reset(tok)
