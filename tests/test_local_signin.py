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


def waiting(c, secret):
    r = launcher(c, secret, "list")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"v", "waiting", "contested"}          # never a code or a request id: the person types their page's code
    return body


def decide(c, secret, code, decision):
    return launcher(c, secret, "decide", code, decision, body={"code": code, "decision": decision})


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
    app, cap, hand, clock = make(max_failures=100)       # deliberate failures below: keep them 401 (a spent budget answers 429)
    return client(app), cap, b64url_decode(hand["secret"]), clock, peer


def signed_in(c, token):
    return c.get("/api/local/session", headers={"X-Agentic-Session": token}).status_code == 200


def bare_claim(c, v):
    """A page without a transaction (typed address, bookmark, second tab) presses "Ask the app window"."""
    return c.post("/api/local/claim", json={"challenge": verifier_challenge(v)})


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
    assert waiting(c, secret)["waiting"] == 0
    # the request can be collected once
    assert redeem(c, r.json()["claim"], v).status_code == 401


# ------------------------------------------------------------------------------------------------------------ interception
def test_another_account_with_the_transaction_id_is_refused_and_changes_nothing(env):
    """A log reader in adm / systemd-journal, or any other local account, sees the transaction id. Where the system can tell that
    its connection is another account's, the request is refused outright: nothing waits, and the person's own page still signs in."""
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    peer["v"] = False
    r = claim(c, tx, verifier())
    assert r.status_code == 403 and r.json()["error"]["code"] == "another_account"
    assert waiting(c, secret)["waiting"] == 0
    peer["v"] = True
    v = verifier()
    mine = claim(c, tx, v).json()
    assert mine["state"] == "approved"                                  # still the first request: the refused one never counted
    assert redeem(c, mine["claim"], v).status_code == 200


def test_an_account_the_system_cannot_name_reaches_only_the_person_who_never_sees_its_code(env):
    """The reviewer's attack (strict snap, where every lookup is None): another account claims the logged id first and fills the
    remaining slots. The person's page still gets in, both are marked contested, the window shows a count and no code, and the
    person's typed code approves their own page only."""
    c, cap, secret, _, peer = env
    peer["v"] = None
    tx = open_tx(c, secret)
    va = verifier()
    attacker = claim(c, tx, va).json()
    assert attacker["state"] == "pending"
    for _ in range(cap.MAX_CLAIMS - 1):
        assert bare_claim(c, verifier()).status_code == 200
    assert bare_claim(c, verifier()).status_code == 429                 # full for pages without a transaction
    vp = verifier()
    page = claim(c, tx, vp)
    assert page.status_code == 200 and page.json()["state"] == "pending"
    w = waiting(c, secret)
    assert w["waiting"] == cap.MAX_CLAIMS and w["contested"] is True
    assert decide(c, secret, page.json()["code"], "approve").json() == {"v": 1, "decided": 1}
    s = redeem(c, page.json()["claim"], vp)
    assert s.status_code == 200 and signed_in(c, s.json()["session_token"])
    assert redeem(c, attacker["claim"], va).status_code == 202            # never approved
    assert decide(c, secret, "*", "deny").json()["decided"] == cap.MAX_CLAIMS - 1
    d = redeem(c, attacker["claim"], va)
    assert d.status_code == 401 and d.json()["error"]["code"] == "sign_in_denied"


def test_an_unknown_account_waits_for_the_person(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    peer["v"] = None                    # the lookup is not possible here (a strict snap), or the socket was not found
    r = claim(c, tx, verifier())
    assert r.json()["state"] == "pending"
    assert waiting(c, secret) == {"v": 1, "waiting": 1, "contested": False}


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
    assert c.post("/api/local/claim", json={"tx": tx}).status_code == 400
    assert c.post("/api/local/claim", json={"tx": tx, "challenge": "short"}).status_code == 400


def test_the_challenge_is_sha256_of_the_verifier():
    v = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"          # RFC 7636 appendix B
    assert verifier_challenge(v) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_the_person_types_their_pages_code_and_only_that_page_is_signed_in(env):
    c, cap, secret, _, peer = env
    peer["v"] = None
    v = verifier()
    r = bare_claim(c, v).json()
    assert len(r["code"]) == 7 and r["code"][3] == "-" and all(ch in "ABCDEFGHJKMNPQRSTUVWXYZ23456789" for ch in r["code"][:3] + r["code"][4:])
    other = bare_claim(c, verifier()).json()
    assert decide(c, secret, "ZZZ-999" if r["code"] != "ZZZ-999" else "YYY-999", "approve").json()["decided"] == 0
    typed = r["code"].lower().replace("-", " ")                     # typed loosely: normalised by the service as by the window
    assert decide(c, secret, cap.normalise_code(typed), "approve").json()["decided"] == 1
    assert redeem(c, other["claim"], verifier()).status_code == 401     # the other page was not approved (and a wrong verifier burns)
    assert redeem(c, r["claim"], verifier()).status_code == 401           # somebody else's verifier: nothing (and it is burned)
    v2 = verifier()
    r2 = bare_claim(c, v2).json()
    decide(c, secret, r2["code"], "approve")
    s = redeem(c, r2["claim"], v2)
    assert s.status_code == 200 and signed_in(c, s.json()["session_token"])


def test_codes_are_normalised_and_anything_else_is_not_a_code():
    n = LocalCapability.normalise_code
    assert n("abc-def") == n(" ab c\tdef ") == n("ABCDEF") == "ABC-DEF"
    for bad in ("", "ABCDE", "ABCDEFG", "ABC-DE1", "OOO-OOO", "ABC-DEÉ", "ABC_DEF", "A" * 40, None, 7):
        assert n(bad) == "", bad


# ------------------------------------------------------------------------------------------------- the launcher's operations
def test_only_the_launcher_can_open_revoke_list_and_decide(env):
    c, cap, secret, _, peer = env
    other = os.urandom(32)
    for op, binding, body in (("open", (), {}), ("revoke", ("t" * 22,), {"tx": "t" * 22}), ("list", (), {}),
                              ("decide", ("ABC-DEF", "approve"), {"code": "ABC-DEF", "decision": "approve"})):
        assert launcher(c, other, op, *binding, body=body).status_code == 401, op
        assert launcher(c, secret, op, *binding, body=body, proof="A" * 43).status_code == 401, op
        sn = _nonce(c)        # a mint proof (another operation's context) is not a sign-in proof
        path = CTX[op][0]
        assert c.post(path, json={"server_nonce": sn, **body}, headers={"X-Launcher-Proof": mint_proof(secret, PORT, sn)}).status_code == 401
    # the code and the decision are bound into the proof: a proof for "deny" cannot approve, one for a code cannot decide another
    peer["v"] = None
    r = bare_claim(c, verifier()).json()
    for code, decision, signed in ((r["code"], "approve", (r["code"], "deny")), (r["code"], "approve", ("ZZZ-999", "approve"))):
        sn = _nonce(c)
        forged = c.post("/api/local/signin/decide", json={"server_nonce": sn, "code": code, "decision": decision},
                        headers={"X-Launcher-Proof": op_proof(secret, CTX["decide"][1], PORT, sn, *signed)})
        assert forged.status_code == 401
    assert waiting(c, secret)["waiting"] == 1
    # there is no approve-all, and malformed targets are refused before any proof is computed (never a 500)
    assert decide(c, secret, "*", "approve").status_code == 401
    assert decide(c, secret, "not a code", "approve").status_code == 401
    assert launcher(c, secret, "revoke", body={"tx": "tx-é"}, proof="A" * 43).status_code == 401
    assert launcher(c, secret, "revoke", "", body={"tx": ["list"]}).status_code == 401
    # and the page's own endpoints never accept a launcher operation
    assert c.get("/api/local/signin/requests").status_code == 405


def test_the_proof_is_bound_to_the_operation_and_its_target():
    secret = bytes(range(32))
    base = op_proof(secret, "agentic-os-signin-revoke-v1", 8787, "C" * 22, "T" * 22)
    assert base == VECTOR_SIGNIN_REVOKE
    assert base != op_proof(secret, "agentic-os-signin-revoke-v1", 8787, "C" * 22, "U" * 22)
    assert base != op_proof(secret, "agentic-os-signin-v1", 8787, "C" * 22, "T" * 22)
    assert op_proof(secret, "agentic-os-signin-decide-v1", 8787, "C" * 22, "ABC-DEF", "approve") == VECTOR_SIGNIN_DECIDE


# key = bytes 0..31; hmac-sha256 over "\n".join(fields), pinned for the Rust side too (capability.rs::pinned_signin_vectors)
VECTOR_SIGNIN_REVOKE = "8isUNorzXT13NKOiIkcpzgt2zCMwBlDAgBtohe4OPGs"
VECTOR_SIGNIN_DECIDE = "znmPFvDUbpQIp49v4qxlksXZadVnESFKq7S5GmJ0ass"


def test_the_pinned_vectors_are_plain_hmac_sha256():
    import hmac as _hmac
    key = bytes(range(32))
    raw = _hmac.new(key, b"agentic-os-signin-decide-v1\n8787\n" + b"C" * 22 + b"\nABC-DEF\napprove", hashlib.sha256).digest()
    assert b64url(raw) == VECTOR_SIGNIN_DECIDE


# ---------------------------------------------------------------------------------------------------- concurrent redemption
def test_two_requests_for_one_transaction_are_never_settled_by_picking_the_first(env):
    c, cap, secret, _, peer = env
    tx = open_tx(c, secret)
    v1, v2 = verifier(), verifier()
    r1 = claim(c, tx, v1).json()
    assert r1["state"] == "approved"
    r2 = claim(c, tx, v2).json()                 # arrives before the first one was collected
    assert r2["state"] == "pending"
    # the first one's automatic approval is gone too: both wait for the person, who is told that two pages used the link
    assert redeem(c, r1["claim"], v1).status_code == 202
    assert waiting(c, secret) == {"v": 1, "waiting": 2, "contested": True}
    # the person types the code their own page shows: that page, and only that page, is signed in
    assert decide(c, secret, r1["code"], "approve").json()["decided"] == 1
    assert redeem(c, r1["claim"], v1).status_code == 200
    assert redeem(c, r2["claim"], v2).status_code == 202


def test_a_transaction_holds_a_bounded_number_of_requests_and_the_newest_always_gets_in(env):
    """Re-review N1: a log reader that names the transaction again and again cannot keep the person's page out; each new request
    pushes out the transaction's own oldest one (whose page can ask again)."""
    c, cap, secret, _, peer = env
    peer["v"] = None
    tx = open_tx(c, secret)
    first_v = verifier()
    first = claim(c, tx, first_v).json()
    for _ in range(3 * cap.MAX_PER_TX):
        assert claim(c, tx, verifier()).status_code == 200
    vp = verifier()
    page = claim(c, tx, vp)
    assert page.status_code == 200 and page.json()["state"] == "pending"
    assert waiting(c, secret) == {"v": 1, "waiting": cap.MAX_PER_TX, "contested": True}
    assert redeem(c, first["claim"], first_v).json()["error"]["code"] == "sign_in_invalid"   # pushed out
    assert decide(c, secret, page.json()["code"], "approve").json()["decided"] == 1
    assert redeem(c, page.json()["claim"], vp).status_code == 200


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
    assert waiting(c, secret)["waiting"] == 1


def test_a_failed_browser_launch_revokes_the_transaction_and_denies_what_already_named_it(env):
    c, cap, secret, _, peer = env
    peer["v"] = None
    tx = open_tx(c, secret)
    v0 = verifier()
    early = claim(c, tx, v0).json()                                # a request that raced the failed launch (nobody's browser got it)
    assert launcher(c, secret, "revoke", tx, body={"tx": tx}).json() == {"v": 1, "revoked": True}
    d = redeem(c, early["claim"], v0)
    assert d.status_code == 401 and d.json()["error"]["code"] == "sign_in_denied"
    assert waiting(c, secret)["waiting"] == 0
    peer["v"] = True
    r = claim(c, tx, verifier()).json()
    assert r["state"] == "pending"                                  # never approved through a revoked transaction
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
    r = bare_claim(c, v).json()
    assert waiting(c, secret)["waiting"] == 1
    clock.t += 121
    assert waiting(c, secret)["waiting"] == 0
    assert decide(c, secret, r["code"], "approve").json()["decided"] == 0
    assert redeem(c, r["claim"], v).status_code == 401


def test_denied_requests_leave_the_waiting_set_at_once(env):
    """A flood of requests can be cleared by the person: Deny all frees every slot, and each denied page learns it was denied."""
    c, cap, secret, _, peer = env
    peer["v"] = None
    flood = [(v, bare_claim(c, v).json()) for v in (verifier() for _ in range(cap.MAX_CLAIMS))]
    assert bare_claim(c, verifier()).status_code == 429
    assert decide(c, secret, "*", "deny").json()["decided"] == cap.MAX_CLAIMS
    v = verifier()
    assert bare_claim(c, v).status_code == 200                          # room again
    v0, r0 = flood[0]
    d = redeem(c, r0["claim"], v0)
    assert d.status_code == 401 and d.json()["error"]["code"] == "sign_in_denied"
    assert redeem(c, flood[1][1]["claim"], verifier()).json()["error"]["code"] == "sign_in_invalid"   # a denied one needs its verifier too


def test_waiting_requests_are_capped_but_a_page_the_app_just_opened_is_never_kept_out(env):
    c, cap, secret, _, peer = env
    peer["v"] = None
    for _ in range(cap.MAX_CLAIMS):
        assert bare_claim(c, verifier()).status_code == 200
    assert bare_claim(c, verifier()).status_code == 429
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
    cid = a.claim(tx, verifier_challenge(v), True)[0]["claim"]
    assert b.redeem(cid, v) == ("invalid", None)
    assert b.claim(tx, verifier_challenge(v), True)[0]["state"] == "pending"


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
