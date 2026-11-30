"""Webhook ingress (integration I-1): per-provider verifiers, the route, and the durable inbox it feeds.

FIXTURE-TESTED. Every signature here is produced by the test with the provider's *documented* scheme and verified by our code;
no provider is contacted and none of these schemes has been exercised against a live service from this repository.
Secrets are assembled at run time from parts so no literal that looks like a credential is committed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3

import pytest

from agentic_os.integration import webhook_verifiers as wv
from agentic_os.integration.durable_inbox import DurableEventInbox
from agentic_os.integration.events import EventRejected
from agentic_os.integration.webhook_route import handle_webhook

NOW = 1_800_000_000.0
SECRET = "".join(["unit", "-", "secret", "-", "0001"])
OTHER = "".join(["unit", "-", "secret", "-", "0002"])


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def _hex(secret, payload: bytes) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


# one signer per provider: (headers, body) for a given payload dict and secret, written from the documented scheme
def sign_meta(secret, body, ts):
    return {"X-Hub-Signature-256": "sha256=" + _hex(secret, body)}


def sign_telegram(secret, body, ts):
    return {"X-Telegram-Bot-Api-Secret-Token": secret}


def sign_stripe(secret, body, ts):
    return {"Stripe-Signature": f"t={int(ts)},v1=" + _hex(secret, f"{int(ts)}.".encode() + body)}


def sign_generic(secret, body, ts):
    return {"X-Webhook-Signature": "sha256=" + _hex(secret, body)}


def sign_chatwoot(secret, body, ts):
    return {"X-Chatwoot-Timestamp": str(int(ts)), "X-Chatwoot-Signature": "sha256=" + _hex(secret, f"{int(ts)}.".encode() + body)}


def sign_twenty(secret, body, ts):
    ms = str(int(ts * 1000))
    return {"X-Twenty-Webhook-Timestamp": ms, "X-Twenty-Webhook-Signature": _hex(secret, ms.encode() + b":" + body)}


def sign_frappe(secret, body, ts):
    return {"X-Frappe-Webhook-Signature": base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()}


SIGNERS = {"meta": sign_meta, "telegram": sign_telegram, "stripe": sign_stripe, "generic": sign_generic,
           "chatwoot": sign_chatwoot, "twenty": sign_twenty, "frappe": sign_frappe}
TIMESTAMPED = ("stripe", "chatwoot", "twenty")
UNTIMED = ("meta", "telegram", "generic", "frappe")
#: the calendar providers (workflow W4) authenticate with a secret the product chose that the provider echoes (a header token, a clientState inside the body), not with a MAC
#: over the body, so the generic cases below that sign and tamper with bytes do not describe them; tests/test_w4_calendar_webhooks.py covers each of those properties for them
CALENDAR = ("google_calendar", "microsoft_graph_calendar")
GENERIC = sorted(p for p in wv.PROVIDERS if p not in CALENDAR)


def payload(provider, n=1):
    d = {"meta": {"object": "whatsapp_business_account", "entry": [{"id": "e", "changes": [{"field": "messages", "n": n}]}]},
         "telegram": {"update_id": 1000 + n, "message": {"text": f"hi {n}"}},
         "stripe": {"id": f"evt_{n}", "type": "payment_intent.succeeded"},
         "generic": {"id": f"g{n}", "type": "thing.created"},
         "chatwoot": {"event": "message_created", "id": n},
         "twenty": {"eventName": "person.created", "n": n},
         "frappe": {"doctype": "Lead", "name": f"LEAD-{n}"}}[provider]
    return json.dumps(d, separators=(",", ":")).encode()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def inbox(tmp_path, clock):
    secrets = {p: SECRET for p in wv.PROVIDERS}
    ib = DurableEventInbox(str(tmp_path / "w" / "inbox.db"), secrets=secrets, clock=clock)
    yield ib
    ib.close()


def post(inbox, provider, body, headers):
    return handle_webhook(inbox, provider, "POST", {}, headers, body)


# ── every provider: authentic, forged, replayed, reordered, duplicated, unconfigured ───────────────────
@pytest.mark.parametrize("provider", GENERIC)
def test_an_authentic_delivery_is_committed_before_it_is_acknowledged(inbox, clock, provider):
    body = payload(provider)
    r = post(inbox, provider, body, SIGNERS[provider](SECRET, body, clock.t))
    assert (r.status, r.body) == (200, {"status": "accepted"})
    assert inbox.count(provider) == 1
    ev = inbox.events[0]
    assert ev.body == body                                            # the exact bytes, stored as received


@pytest.mark.parametrize("provider", GENERIC)
def test_a_forged_delivery_is_refused_and_leaves_no_state(inbox, clock, provider):
    body = payload(provider)
    forged_secret = post(inbox, provider, body, SIGNERS[provider](OTHER, body, clock.t))
    tampered = post(inbox, provider, body + b" ", SIGNERS[provider](SECRET, body, clock.t))
    unsigned = post(inbox, provider, body, {})
    # Telegram's scheme is a shared token in a header, not a MAC over the body: a body edited in transit is not detectable by it
    assert (forged_secret.status, unsigned.status) == (401, 401)
    assert tampered.status == (200 if provider == "telegram" else 401)
    assert inbox.count() == (1 if provider == "telegram" else 0)


@pytest.mark.parametrize("provider", GENERIC)
def test_an_unconfigured_provider_accepts_nothing(tmp_path, clock, provider):
    ib = DurableEventInbox(str(tmp_path / "i.db"), secrets={}, clock=clock)
    body = payload(provider)
    r = post(ib, provider, body, SIGNERS[provider]("", body, clock.t))
    assert r.status == 503 and ib.count() == 0
    ib.close()


@pytest.mark.parametrize("provider", GENERIC)
def test_a_replayed_delivery_is_acknowledged_once_and_stored_once(inbox, clock, provider):
    body = payload(provider)
    h = SIGNERS[provider](SECRET, body, clock.t)
    assert post(inbox, provider, body, h).body == {"status": "accepted"}
    assert post(inbox, provider, body, h).body == {"status": "duplicate"}
    clock.t += 30
    assert post(inbox, provider, body, SIGNERS[provider](SECRET, body, clock.t)).body == {"status": "duplicate"}   # re-signed retry
    assert inbox.count() == 1


@pytest.mark.parametrize("provider", GENERIC)
def test_deliveries_may_arrive_reordered_and_duplicated(inbox, clock, provider):
    bodies = [payload(provider, n) for n in (3, 1, 2)]
    for b in bodies + bodies[::-1]:
        post(inbox, provider, b, SIGNERS[provider](SECRET, b, clock.t))
    assert inbox.count() == 3
    assert [e.body for e in inbox.events] == bodies                  # kept in arrival order; nothing relies on provider order


@pytest.mark.parametrize("provider", TIMESTAMPED)
@pytest.mark.parametrize("skew", [-301, 301, 86400])
def test_a_signature_outside_the_tolerance_is_refused(inbox, clock, provider, skew):
    body = payload(provider)
    r = post(inbox, provider, body, SIGNERS[provider](SECRET, body, clock.t + skew))
    assert r.status == 401 and inbox.count() == 0


@pytest.mark.parametrize("provider", TIMESTAMPED)
def test_a_captured_signature_cannot_be_replayed_after_the_window(inbox, clock, provider):
    body = payload(provider)
    h = SIGNERS[provider](SECRET, body, clock.t)
    assert post(inbox, provider, body, h).status == 200
    clock.t += 3600
    assert post(inbox, provider, body, h).status == 401


@pytest.mark.parametrize("provider", GENERIC)
def test_the_signature_is_checked_over_the_raw_bytes_before_any_parsing(inbox, clock, provider, monkeypatch):
    """A body that is not JSON at all is still authentic or not by its bytes; parsing is never needed to refuse it."""
    def boom(*a, **k):
        raise AssertionError("the body was parsed before it was verified")
    monkeypatch.setattr(wv, "_json", boom)
    body = payload(provider)
    assert post(inbox, provider, body, SIGNERS[provider](OTHER, body, clock.t)).status == 401
    monkeypatch.undo()
    junk = b"\xff\xfe not json at all"
    r = post(inbox, provider, junk, SIGNERS[provider](SECRET, junk, clock.t))
    assert r.status == 200                                            # authentic bytes, unparseable: identity falls back to the digest
    assert inbox.evidence(provider, wv.digest_id(junk))["intact"] is True


@pytest.mark.parametrize("provider", GENERIC)
def test_an_oversized_body_is_refused_before_any_signature_work(inbox, clock, provider, monkeypatch):
    spec = wv.PROVIDERS[provider]
    monkeypatch.setattr(inbox, "secret_for", lambda p: pytest.fail("a MAC was computed for an oversized body"))
    r = post(inbox, provider, b"x" * (spec.max_body + 1), {})
    assert r.status == 413 and inbox.count() == 0


def test_no_signature_or_credential_header_is_stored(inbox, clock):
    body = payload("stripe")
    h = {**sign_stripe(SECRET, body, clock.t), "Authorization": "x", "Cookie": "y", "X-Request-Id": "r1", "Content-Type": "application/json"}
    post(inbox, "stripe", body, h)
    stored = inbox.events[0].headers
    assert stored == {"content-type": "application/json", "x-request-id": "r1"}


def test_an_unknown_provider_and_a_wrong_method(inbox):
    assert post(inbox, "nope", b"{}", {}).status == 404
    assert handle_webhook(inbox, "stripe", "GET", {}, {}, b"").status == 405
    assert handle_webhook(inbox, "stripe", "PUT", {}, {}, b"").status == 405


def test_no_2xx_without_a_durable_commit(inbox, clock, monkeypatch):
    def fail(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(inbox, "_record", fail)
    body = payload("stripe")
    r = post(inbox, "stripe", body, sign_stripe(SECRET, body, clock.t))
    assert r.status == 500


def test_the_commit_survives_a_restart_before_anything_is_processed(tmp_path, clock):
    path = str(tmp_path / "i.db")
    a = DurableEventInbox(path, secrets={"stripe": SECRET}, clock=clock)
    body = payload("stripe")
    assert post(a, "stripe", body, sign_stripe(SECRET, body, clock.t)).status == 200
    a.close()
    b = DurableEventInbox(path, secrets={"stripe": SECRET}, clock=clock)            # a new process, same file
    assert b.counts()["pending"] == 1
    assert post(b, "stripe", body, sign_stripe(SECRET, body, clock.t)).body == {"status": "duplicate"}
    b.close()


# ── provider specifics ───────────────────────────────────────────────────────────────────────────────
def test_stripe_accepts_any_of_several_v1_signatures_while_a_secret_is_rolling(inbox, clock):
    body = payload("stripe")
    t = int(clock.t)
    old = _hex(OTHER, f"{t}.".encode() + body)
    new = _hex(SECRET, f"{t}.".encode() + body)
    assert post(inbox, "stripe", body, {"Stripe-Signature": f"t={t},v1={old},v1={new}"}).status == 200


def test_stripe_ignores_a_v0_scheme_and_a_malformed_header(inbox, clock):
    body = payload("stripe")
    t = int(clock.t)
    for h in (f"t={t},v0={_hex(SECRET, f'{t}.'.encode() + body)}", "garbage", f"t=abc,v1={'0' * 64}", f"v1={'0' * 64}"):
        assert post(inbox, "stripe", body, {"Stripe-Signature": h}).status == 401


def test_telegram_dedups_on_update_id_even_if_the_bytes_differ(inbox, clock):
    a = json.dumps({"update_id": 77, "message": {"text": "a"}}).encode()
    b = json.dumps({"update_id": 77, "message": {"text": "a "}}).encode()
    assert post(inbox, "telegram", a, sign_telegram(SECRET, a, 0)).body == {"status": "accepted"}
    assert post(inbox, "telegram", b, sign_telegram(SECRET, b, 0)).body == {"status": "duplicate"}


def test_stripe_dedups_on_the_event_id(inbox, clock):
    a = json.dumps({"id": "evt_9", "type": "x", "k": 1}).encode()
    b = json.dumps({"id": "evt_9", "type": "x", "k": 2}).encode()
    assert post(inbox, "stripe", a, sign_stripe(SECRET, a, clock.t)).body == {"status": "accepted"}
    assert post(inbox, "stripe", b, sign_stripe(SECRET, b, clock.t)).body == {"status": "duplicate"}


def test_meta_aliases_share_the_scheme_but_keep_their_own_secrets_and_dedup_space(tmp_path, clock):
    ib = DurableEventInbox(str(tmp_path / "i.db"), secrets={"whatsapp": SECRET, "messenger": OTHER}, clock=clock)
    body = payload("meta")
    assert post(ib, "whatsapp", body, sign_meta(SECRET, body, 0)).status == 200
    assert post(ib, "messenger", body, sign_meta(SECRET, body, 0)).status == 401
    assert post(ib, "messenger", body, sign_meta(OTHER, body, 0)).status == 200
    assert ib.count() == 2
    ib.close()


@pytest.mark.parametrize("query,token,expect", [
    ({"hub.mode": "subscribe", "hub.verify_token": "tok", "hub.challenge": "1158201444"}, "tok", (200, "1158201444")),
    ({"hub.mode": "subscribe", "hub.verify_token": "bad", "hub.challenge": "1"}, "tok", (403, None)),
    ({"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"}, "", (403, None)),          # no token configured: closed
    ({"hub.mode": "unsubscribe", "hub.verify_token": "tok", "hub.challenge": "1"}, "tok", (403, None)),
    ({"hub.mode": "subscribe", "hub.verify_token": "tok", "hub.challenge": "<script>"}, "tok", (403, None)),   # nothing hostile is echoed
    ({"hub.mode": "subscribe", "hub.verify_token": "tok"}, "tok", (403, None)),
])
def test_meta_handshake(inbox, query, token, expect):
    r = handle_webhook(inbox, "whatsapp", "GET", query, {}, b"", verify_tokens={"whatsapp": token})
    assert r.status == expect[0]
    if expect[1]:
        assert r.body == expect[1] and r.content_type == "text/plain"


def test_only_meta_answers_a_get_handshake(inbox):
    assert handle_webhook(inbox, "telegram", "GET", {"hub.mode": "subscribe"}, {}, b"").status == 405


def test_frappe_has_no_timestamp_so_replay_is_the_digest_dedup_only(inbox, clock):
    body = payload("frappe")
    h = sign_frappe(SECRET, body, 0)
    clock.t += 10 * 86400                                              # a very old but authentic capture is accepted once...
    assert post(inbox, "frappe", body, h).body == {"status": "accepted"}
    assert post(inbox, "frappe", body, h).body == {"status": "duplicate"}   # ...and never twice while the key is retained


# ── the parent class contract, durable and fail closed ───────────────────────────────────────────────
def test_the_parent_ingest_shape_is_kept_but_never_skips_verification(tmp_path, clock):
    ib = DurableEventInbox(str(tmp_path / "i.db"), secrets={"acme": SECRET}, clock=clock)
    body = b'{"id":"1"}'
    good = {"x-signature": "sha256=" + _hex(SECRET, body)}
    with pytest.raises(EventRejected):
        ib.ingest("acme", "t", "1", body, headers={"x-signature": "sha256=deadbeef"})
    with pytest.raises(EventRejected):
        ib.ingest("nobody-configured", "t", "1", body, headers=good)            # the parent would have accepted this unsigned
    assert ib.ingest("acme", "t", "1", body, headers=good) is not None
    assert ib.ingest("acme", "t", "1", body, headers=good) is None
    assert ib.count("acme") == 1
    ib.close()


def test_a_durable_inbox_needs_a_file(tmp_path):
    with pytest.raises(ValueError):
        DurableEventInbox(":memory:")


# ── the HTTP route, mounted on an app the way the gate-notify callback is ────────────────────────────────
def _app(tmp_path, clock, env=None):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.integration import webhook_route
    app = FastAPI()
    e = {"AGENTIC_OS_WEBHOOKS": "1", "AGENTIC_OS_WEBHOOK_DB": str(tmp_path / "w.db"),
         "AGENTIC_OS_WEBHOOK_SECRET_STRIPE": SECRET, "AGENTIC_OS_WEBHOOK_SECRET_WHATSAPP": SECRET,
         "AGENTIC_OS_WEBHOOK_VERIFY_TOKEN_WHATSAPP": "verify-" + "me"}
    e.update(env or {})
    inbox = webhook_route.install_from_env(app, e, clock=clock)
    return TestClient(app), inbox


def test_the_route_is_not_mounted_unless_enabled(tmp_path, clock):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agentic_os.integration import webhook_route
    app = FastAPI()
    assert webhook_route.install_from_env(app, {"AGENTIC_OS_WEBHOOK_SECRET_STRIPE": SECRET}) is None
    assert TestClient(app).post("/api/webhooks/stripe", content=b"{}").status_code == 404


def test_the_route_end_to_end(tmp_path, clock):
    client, inbox = _app(tmp_path, clock)
    body = payload("stripe")
    r = client.post("/api/webhooks/stripe", content=body, headers=sign_stripe(SECRET, body, clock.t))
    assert (r.status_code, r.json()) == (200, {"status": "accepted"}) and inbox.count() == 1
    assert client.post("/api/webhooks/stripe", content=body, headers=sign_stripe(SECRET, body, clock.t)).json() == {"status": "duplicate"}
    assert client.post("/api/webhooks/stripe", content=body, headers=sign_stripe(OTHER, body, clock.t)).status_code == 401
    assert client.post("/api/webhooks/telegram", content=b"{}").status_code == 503             # known provider, no secret configured
    assert client.post("/api/webhooks/nope", content=b"{}").status_code == 404
    assert inbox.count() == 1
    inbox.close()


def test_the_route_answers_the_meta_handshake_and_the_signed_post(tmp_path, clock):
    client, inbox = _app(tmp_path, clock)
    ok = client.get("/api/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"})
    assert (ok.status_code, ok.text) == (200, "42")
    assert client.get("/api/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "42"}).status_code == 403
    body = payload("meta")
    assert client.post("/api/webhooks/whatsapp", content=body, headers=sign_meta(SECRET, body, 0)).status_code == 200
    assert client.post("/api/webhooks/whatsapp", content=body, headers=sign_meta(OTHER, body, 0)).status_code == 401
    inbox.close()


def test_the_route_refuses_an_oversized_body_from_the_declared_length(tmp_path, clock):
    client, inbox = _app(tmp_path, clock)
    r = client.post("/api/webhooks/stripe", content=b"x" * (wv.MAX_BODY_DEFAULT + 1), headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and inbox.count() == 0
    inbox.close()


def test_secrets_never_appear_in_a_response_or_the_stored_evidence(tmp_path, clock):
    client, inbox = _app(tmp_path, clock)
    body = payload("stripe")
    r = client.post("/api/webhooks/stripe", content=body, headers={**sign_stripe(SECRET, body, clock.t), "Authorization": "Bearer abc"})
    assert SECRET not in r.text
    assert SECRET not in json.dumps(inbox.events[0].headers) and "authorization" not in inbox.events[0].headers
    inbox.close()
