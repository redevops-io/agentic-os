"""The sign-in handover (docs/LOCAL_API_SECURITY.md 4.3): a NON-SECRET transaction id in the URL, a verifier that only the page
holds, and an approval that comes either from the connection's OS account or from the person in the app window.

Covers what the owner asked to be tested: interception (another account; the transaction id replayed from a log; a request
without the verifier), concurrent redemption, delayed browser start-up, a failed browser launch, expiry, and the end of
everything with the service (Stop). The launcher's side of the same contract is tested in deploy/launcher/src-tauri
(capability.rs, and the real-sidecar test in launch.rs).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import agentic_os.local_peer as local_peer
from agentic_os.local_capability import (LocalCapability, b64url, b64url_decode, op_proof, verifier_challenge, mint_proof)
from tests.test_local_capability import PORT, Clock, client, make

CTX = {"open": ("/api/local/signin", "agentic-os-signin-v1"), "revoke": ("/api/local/signin/revoke", "agentic-os-signin-revoke-v1"),
       "list": ("/api/local/signin/requests", "agentic-os-signin-list-v1"), "decide": ("/api/local/signin/decide", "agentic-os-signin-decide-v1")}


def _nonce(c):
    return c.post("/api/local/handshake", json={"client_nonce": b64url(os.urandom(16))}).json()["server_nonce"]


def launcher(c, secret, op, *binding, body=None, proof=None):
    path, ctx = CTX[op]
    sn = _nonce(c)
    p = op_proof(secret, ctx, PORT, sn, *binding) if proof is None else proof
    return c.post(path, json={"server_nonce": sn, **(body or {})}, headers={"X-Launcher-Proof": p})


def open_tx(c, secret):
    r = launcher(c, secret, "open")
    assert r.status_code == 200, r.text
    assert r.json()["expires_in"] == 60
    return r.json()["tx"]


def verifier():
    return b64url(os.urandom(32))


def claim(c, tx, v):
    return c.post("/api/local/claim", json={"tx": tx, "challenge": verifier_challenge(v)})


def redeem(c, cid, v):
    return c.post("/api/local/claim/redeem", json={"claim": cid, "verifier": v})


def requests_waiting(c, secret):
    r = launcher(c, secret, "list")
    assert r.status_code == 200
    return r.json()["requests"]


def decide(c, secret, req, decision):
    return launcher(c, secret, "decide", req, decision, body={"request": req, "decision": decision})


@pytest.fixture
def peer(monkeypatch):
    """What local_peer says about every connection (the real lookup is tested at the end with real sockets)."""
    answer = {"v": True, "calls": 0}

    def fake(p, s):
        answer["calls"] += 1
        return answer["v"]
    monkeypatch.setattr(local_peer, "peer_is_same_user", fake)
    return answer


@pytest.fixture
def env(peer):
    app, cap, hand, clock = make()
    return client(app), cap, b64url_decode(hand["secret"]), clock, peer


def signed_in(c, token):
    return c.get("/api/local/session", headers={"X-Agentic-Session": token}).status_code == 200


# --------------------------------------------------------------------------------------------------------- the happy path
def test_the_browser_the_app_opened_signs_in_without_a_question_and_nothing_redeemable_was_in_the_url(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    v = verifier()
    r = claim(c, tx, v)
    assert r.status_code == 200 and r.json()["state"] == "approved" and peer["calls"] == 1
    s = redeem(c, r.json()["claim"], v)
    assert s.status_code == 200 and "set-cookie" not in s.headers
    assert signed_in(c, s.json()["session_token"])
    assert s.json()["expires_in"] == 86400
    assert requests_waiting(c, secret) == []
    # the request can be collected once
    assert redeem(c, r.json()["claim"], v).status_code == 401


# ------------------------------------------------------------------------------------------------------------ interception
def test_another_account_with_the_transaction_id_only_reaches_the_person_who_says_no(env):
    """A log reader in adm / systemd-journal, or any other local account, sees the transaction id. Its request is never approved by
    the connection; it waits in the app window, showing a code the person's own page does not show."""
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    peer["v"] = False
    v = verifier()
    r = claim(c, tx, v)
    assert r.json()["state"] == "pending"
    assert redeem(c, r.json()["claim"], v).status_code == 202
    [w] = requests_waiting(c, secret)
    assert w["code"] == r.json()["code"] and w["same_user"] is False and w["opened_by_app"] is True
    assert decide(c, secret, w["request"], "deny").json() == {"v": 1, "decided": True}
    d = redeem(c, r.json()["claim"], v)
    assert d.status_code == 401 and d.json()["error"]["code"] == "sign_in_denied"


def test_an_unknown_account_is_treated_like_another_one(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    peer["v"] = None                    # the lookup is not possible here (a strict snap), or the socket was not found
    r = claim(c, tx, verifier())
    assert r.json()["state"] == "pending"


def test_the_transaction_id_replayed_from_a_log_after_the_browser_used_it_signs_nobody_in(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    v = verifier()
    ok = claim(c, tx, v).json()
    assert redeem(c, ok["claim"], v).status_code == 200
    # later, anyone with the id from the journal, even from this account: the transaction was used, so the person is asked
    v2 = verifier()
    again = claim(c, tx, v2).json()
    assert again["state"] == "pending"
    assert redeem(c, again["claim"], v2).status_code == 202


def test_a_request_without_the_verifier_gets_nothing_and_loses_the_request(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    v = verifier()
    r = claim(c, tx, v).json()
    assert r["state"] == "approved"
    for bad in ({"claim": r["claim"]}, {"claim": r["claim"], "verifier": ""}, {"claim": r["claim"], "verifier": "x" * 43}):
        assert c.post("/api/local/claim/redeem", json=bad).status_code == 401
    # the wrong verifier burned the request: even the right one is refused now
    assert redeem(c, r["claim"], v).status_code == 401
    # and a request must carry a well-formed commitment at all
    assert c.post("/api/local/claim", json={"tx": tx}).status_code == 429
    assert c.post("/api/local/claim", json={"tx": tx, "challenge": "short"}).status_code == 429


def test_the_challenge_is_sha256_of_the_verifier():
    v = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"          # RFC 7636 appendix B
    assert verifier_challenge(v) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_the_person_approves_the_request_of_their_page_and_only_that_page_collects_it(env):
    c, cap, secret, _, peer = env
    peer["v"] = None
    v = verifier()
    r = c.post("/api/local/claim", json={"challenge": verifier_challenge(v)}).json()   # a page without a transaction
    [w] = requests_waiting(c, secret)
    assert w["opened_by_app"] is False and w["code"] == r["code"] and len(r["code"]) == 7 and r["code"][3] == "-"
    assert decide(c, secret, w["request"], "approve").json()["decided"] is True
    assert redeem(c, r["claim"], verifier()).status_code == 401           # somebody else's verifier: nothing (and it is burned)
    v2 = verifier()
    r2 = c.post("/api/local/claim", json={"challenge": verifier_challenge(v2)}).json()
    [w2] = requests_waiting(c, secret)
    decide(c, secret, w2["request"], "approve")
    s = redeem(c, r2["claim"], v2)
    assert s.status_code == 200 and signed_in(c, s.json()["session_token"])


# ------------------------------------------------------------------------------------------------- the launcher's operations
def test_only_the_launcher_can_open_revoke_list_and_decide(peer):
    app, cap, hand, _ = make(max_failures=100)        # many deliberate failures: keep them all 401 (a spent budget answers 429)
    c, secret = client(app), b64url_decode(hand["secret"])
    other = os.urandom(32)
    for op, binding, body in (("open", (), {}), ("revoke", ("t" * 22,), {"tx": "t" * 22}), ("list", (), {}),
                              ("decide", ("r" * 32, "approve"), {"request": "r" * 32, "decision": "approve"})):
        assert launcher(c, other, op, *binding, body=body).status_code == 401, op
        assert launcher(c, secret, op, *binding, body=body, proof="A" * 43).status_code == 401, op
        sn = _nonce(c)        # a mint proof (another operation's context) is not a sign-in proof
        path = CTX[op][0]
        assert c.post(path, json={"server_nonce": sn, **body}, headers={"X-Launcher-Proof": mint_proof(secret, PORT, sn)}).status_code == 401
    # the decision is bound into the proof: a proof for "deny" cannot approve
    peer["v"] = None
    v = verifier()
    c.post("/api/local/claim", json={"challenge": verifier_challenge(v)})
    [w] = requests_waiting(c, secret)
    sn = _nonce(c)
    forged = c.post("/api/local/signin/decide", json={"server_nonce": sn, "request": w["request"], "decision": "approve"},
                    headers={"X-Launcher-Proof": op_proof(secret, CTX["decide"][1], PORT, sn, w["request"], "deny")})
    assert forged.status_code == 401
    assert len(requests_waiting(c, secret)) == 1
    # and the page's own endpoints never accept a launcher operation
    assert c.get("/api/local/signin/requests").status_code == 405


def test_the_proof_is_bound_to_the_operation_and_its_target():
    secret = bytes(range(32))
    base = op_proof(secret, "agentic-os-signin-revoke-v1", 8787, "C" * 22, "T" * 22)
    assert base == VECTOR_SIGNIN_REVOKE
    assert base != op_proof(secret, "agentic-os-signin-revoke-v1", 8787, "C" * 22, "U" * 22)
    assert base != op_proof(secret, "agentic-os-signin-v1", 8787, "C" * 22, "T" * 22)
    assert op_proof(secret, "agentic-os-signin-decide-v1", 8787, "C" * 22, "R" * 32, "approve") == VECTOR_SIGNIN_DECIDE


# key = bytes 0..31; computed independently of agentic_os (hmac-sha256 over "\n".join(fields)), pinned for the Rust side too
VECTOR_SIGNIN_REVOKE = "8isUNorzXT13NKOiIkcpzgt2zCMwBlDAgBtohe4OPGs"
VECTOR_SIGNIN_DECIDE = "jjCuujUJRi3Kz7NPBw5XrOpYMDlzyEjPc3qxoGkEpUE"


# ---------------------------------------------------------------------------------------------------- concurrent redemption
def test_two_requests_for_one_transaction_are_never_settled_by_picking_the_first(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    v1, v2 = verifier(), verifier()
    r1 = claim(c, tx, v1).json()
    assert r1["state"] == "approved"
    r2 = claim(c, tx, v2).json()                 # arrives before the first one was collected
    assert r2["state"] == "pending"
    # the first one's automatic approval is gone too: both wait for the person, both shown
    assert redeem(c, r1["claim"], v1).status_code == 202
    waiting = requests_waiting(c, secret)
    assert {w["code"] for w in waiting} == {r1["code"], r2["code"]} and all(w["contested"] for w in waiting)


def test_concurrent_redemptions_of_one_approved_request_give_one_session(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    v = verifier()
    cid = claim(c, tx, v).json()["claim"]
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda _: cap.redeem(cid, v)[0], range(16)))
    assert results.count("ok") == 1 and set(results) <= {"ok", "invalid"}


# --------------------------------------------------------------------------------------- delayed start-up, failure, expiry
def test_a_browser_that_starts_late_is_signed_in_while_the_transaction_lives_then_asks(env):
    c, cap, secret, clock, peer = env
    tx = open_tx(c, secret)
    clock.t += 59
    v = verifier()
    assert claim(c, tx, v).json()["state"] == "approved"
    tx2 = open_tx(c, secret)
    clock.t += 61
    late = claim(c, tx2, v).json()
    assert late["state"] == "pending"            # too late for the transaction: the page asks the person instead
    assert requests_waiting(c, secret)[0]["opened_by_app"] is False


def test_a_failed_browser_launch_revokes_the_transaction_at_once(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    assert launcher(c, secret, "revoke", tx, body={"tx": tx}).json() == {"v": 1, "revoked": True}
    r = claim(c, tx, verifier()).json()
    assert r["state"] == "pending"
    assert launcher(c, secret, "revoke", tx, body={"tx": tx}).json()["revoked"] is True      # idempotent while it lives
    # a revoke proof for one transaction cannot revoke another
    tx2 = open_tx(c, secret)
    sn = _nonce(c)
    assert c.post("/api/local/signin/revoke", json={"server_nonce": sn, "tx": tx2},
                  headers={"X-Launcher-Proof": op_proof(secret, CTX["revoke"][1], PORT, sn, tx)}).status_code == 401
    assert claim(c, tx2, verifier()).json()["state"] == "approved"


def test_requests_expire_and_cannot_be_approved_or_collected_afterwards(env):
    c, cap, secret, clock, peer = env
    peer["v"] = None
    v = verifier()
    r = c.post("/api/local/claim", json={"challenge": verifier_challenge(v)}).json()
    [w] = requests_waiting(c, secret)
    clock.t += 121
    assert requests_waiting(c, secret) == []
    assert decide(c, secret, w["request"], "approve").json()["decided"] is False
    assert redeem(c, r["claim"], v).status_code == 401


def test_waiting_requests_are_capped_but_a_page_the_app_just_opened_is_never_kept_out(env):
    c, cap, secret, _, peer = env
    peer["v"] = None
    for _ in range(cap.MAX_CLAIMS):
        assert c.post("/api/local/claim", json={"challenge": verifier_challenge(verifier())}).status_code == 200
    assert c.post("/api/local/claim", json={"challenge": verifier_challenge(verifier())}).status_code == 429
    peer["v"] = True
    tx = open_tx(c, secret)
    v = verifier()
    r = claim(c, tx, v)
    assert r.status_code == 200 and r.json()["state"] == "approved"
    assert redeem(c, r.json()["claim"], v).status_code == 200


def test_stop_ends_every_transaction_and_request():
    """Stop ends the service process: all of this state is in its memory only, so a new start knows none of it."""
    a, b = LocalCapability(port=PORT), LocalCapability(port=PORT)
    tx = a.open_transaction()["tx"]
    v = verifier()
    cid = a.claim(tx, verifier_challenge(v), True)["claim"]
    assert b.redeem(cid, v) == ("invalid", None)
    assert b.claim(tx, verifier_challenge(v), True)["state"] == "pending"


def test_cross_site_pages_cannot_ask_for_a_sign_in(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    body = {"tx": tx, "challenge": verifier_challenge(verifier())}
    assert c.post("/api/local/claim", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/local/claim", json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/local/claim", content=b"tx=1", headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 415


# ----------------------------------------------------------------------------------------- the real connection lookup
def test_proc_net_parsing_names_the_owner_of_the_browsers_end_only():
    lines = [
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode",
        "   0: 0100007F:2253 0100007F:C350 01 00000000:00000000 00:00000000 00000000  1000        0 1 1",   # server's end
        "   1: 0100007F:C350 0100007F:2253 01 00000000:00000000 00:00000000 00000000  1001        0 2 1",   # peer's end
        "   2: 0101A8C0:C350 0100007F:2253 01 00000000:00000000 00:00000000 00000000  1002        0 3 1",   # other address
    ]
    if sys.byteorder != "little":
        pytest.skip("the sample is in little-endian /proc notation")
    assert local_peer.uid_from_proc_net(lines, ("127.0.0.1", 0xC350), ("127.0.0.1", 0x2253)) == 1001
    assert local_peer.uid_from_proc_net(lines, ("127.0.0.1", 0xC351), ("127.0.0.1", 0x2253)) is None
    v6 = ["   0: 0000000000000000FFFF00000100007F:C350 0000000000000000FFFF00000100007F:2253 01 0:0 0:0 0 1003 0 4 1"]
    assert local_peer.uid_from_proc_net(v6, ("127.0.0.1", 0xC350), ("127.0.0.1", 0x2253)) == 1003


@pytest.mark.parametrize("family,host", [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")])
def test_a_connection_from_this_account_is_recognised_on_this_system(family, host):
    """The real lookup on the system the tests run on (Linux, macOS, Windows in CI): a loopback connection made by this account
    is recognised, and a port nobody uses is not."""
    if not socket.has_ipv6 and family == socket.AF_INET6:
        pytest.skip("no IPv6")
    srv = socket.socket(family)
    try:
        srv.bind((host, 0))
    except OSError:
        pytest.skip("no " + host)
    srv.listen(1)
    port = srv.getsockname()[1]
    cli = socket.create_connection((host, port))
    conn, peer_addr = srv.accept()
    try:
        assert local_peer.peer_is_same_user(peer_addr[:2], (host, port)) is True
        unused = socket.socket(family)
        unused.bind((host, 0))
        free = unused.getsockname()[1]
        unused.close()
        assert local_peer.peer_is_same_user((host, free), (host, port)) is None
    finally:
        for s in (cli, conn, srv):
            s.close()


def test_a_real_server_signs_in_a_real_connection_from_this_account(tmp_path):
    """End to end over real sockets: the transaction, the claim (whose connection the service looks up), the verifier."""
    uvicorn = pytest.importorskip("uvicorn")
    import json
    import urllib.request
    from agentic_os.projects_api import SampleProjectionProvider, mounted_app
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    cap = LocalCapability(port=port)
    hand = cap.launcher_handoff("127.0.0.1", port, "")
    secret = b64url_decode(hand["secret"])
    app = mounted_app("", SampleProjectionProvider(), capability=cap)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    t = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    t.start()
    try:
        deadline = time.time() + 20
        while not server.started and time.time() < deadline:
            time.sleep(0.05)

        def post(path, body, headers=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", **(headers or {})})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")

        sn = post("/api/local/handshake", {"client_nonce": b64url(os.urandom(16))})[1]["server_nonce"]
        st, out = post("/api/local/signin", {"server_nonce": sn},
                       {"X-Launcher-Proof": op_proof(secret, "agentic-os-signin-v1", port, sn)})
        assert st == 200
        v = verifier()
        st, cl = post("/api/local/claim", {"tx": out["tx"], "challenge": verifier_challenge(v)})
        assert st == 200 and cl["state"] == "approved", cl
        st, sess = post("/api/local/claim/redeem", {"claim": cl["claim"], "verifier": v})
        assert st == 200 and sess["session_token"]
    finally:
        server.should_exit = True
        t.join(10)
