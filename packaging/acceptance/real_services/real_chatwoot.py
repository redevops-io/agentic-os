"""Part 3 of the real-service tier: webhooks, the inbound pipeline and the outbound boundary against a REAL self-hosted Chatwoot (Community Edition, API channel).

    python real_chatwoot.py <evidence.json>      (environment: AOSREAL_STATE, set by run.sh)

REAL: Chatwoot (rails, sidekiq, postgres, redis in this project's containers): its REST API, its webhook deliveries and the signatures it really sends.
SIMULATED / HARNESS-LOCAL, stated in the evidence: the customer (messages are posted through Chatwoot's API as an incoming message on an API-channel inbox: there is no
WhatsApp, e-mail or web-widget channel); the Chatwoot adapter and its two extra operations (``chatwoot_boundary.py``: the product's W2 adapter is a separate branch).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.integration.durable_inbox import DurableEventInbox
from agentic_os.integration.webhook_verifiers import verify_chatwoot

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chatwoot_boundary as cwb   # noqa: E402
from common import Evidence, FaultProxy, HookReceiver, state   # noqa: E402

RUN = uuid.uuid4().hex[:6]
REAL = ["Chatwoot REST API and webhook deliveries (real self-hosted Chatwoot)"]
T = "acme"


class CW:
    """An independent Chatwoot client (urllib; no product code)."""

    def __init__(self, st, token=None):
        self.base, self.account, self.token = st["base_url"], st["account_id"], token or st["token"]

    def call(self, method, path, body=None, token=None, timeout=30):
        req = urllib.request.Request(f"{self.base}/api/v1/accounts/{self.account}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"api_access_token": token or self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"raw": raw[:200].decode("utf-8", "replace")}

    def messages(self, conv):
        return (self.call("GET", f"/conversations/{conv}/messages")[1] or {}).get("payload") or []

    def status(self, conv):
        return (self.call("GET", f"/conversations/{conv}")[1] or {}).get("status")


def new_customer(cw, st, tag):
    em = f"qa-cw-{RUN}-{tag}@example.invalid"
    s, c = cw.call("POST", "/contacts", {"inbox_id": st["inbox_id"], "name": f"Qa {tag}", "email": em})
    contact = (c["payload"].get("contact") or c["payload"])
    src = (c["payload"].get("contact_inbox") or contact["contact_inboxes"][0])["source_id"]
    s, conv = cw.call("POST", "/conversations", {"inbox_id": st["inbox_id"], "contact_id": contact["id"], "source_id": src})
    return em, contact["id"], conv["id"]


def customer_says(cw, conv, text):
    return cw.call("POST", f"/conversations/{conv}/messages", {"content": text, "message_type": "incoming"})


def map_message_created(d):
    """Harness-local mapper from a Chatwoot ``message_created`` payload to an inbound record. Only a customer's own, non-private message is inbound: Chatwoot also
    sends message_created for every message the team or this system writes (outgoing and private), and those must not come back in as customer messages."""
    if d.get("event") != "message_created":
        return None
    if d.get("message_type") != "incoming" or d.get("private"):
        return None
    sender = d.get("sender") or {}
    conv = d.get("conversation") or {}
    return {"conversation": conv.get("id"), "message_id": d.get("id"), "text": d.get("content") or "", "email": sender.get("email") or "", "inbox_id": (d.get("inbox") or {}).get("id")}


def main(out_path: str) -> int:
    ev = Evidence("chatwoot", "chatwoot")
    st = state("chatwoot")
    cw = CW(st)
    ev.fact("chatwoot_image", st["image"])
    ev.fact("chatwoot_version", st["version"])
    ev.fact("services", st["services"])
    ev.fact("simulated_or_harness_local", ["the customer (an incoming message posted through Chatwoot's API on an API-channel inbox)", "the Chatwoot adapter and two extra operations (chatwoot_boundary.py)"])

    def ok(cid, cond, detail="", ops="", sim=None):
        return ev.check(cid, cond, detail, ran_against=REAL, simulated=sim or [], operations=ops)

    work = tempfile.mkdtemp(prefix="aosreal-cw-")
    inbox_acc = DurableEventInbox(os.path.join(work, "acc.db"), secrets={"chatwoot": st["webhook_secret"]})
    inbox_inb = DurableEventInbox(os.path.join(work, "inb.db"), secrets={"chatwoot": st["inbox_secret"]})
    rcv = HookReceiver(st["hook_port"], {"/account": ("chatwoot", inbox_acc), "/inbox": ("chatwoot", inbox_inb)})
    proxy = FaultProxy("127.0.0.1", st["port"])
    try:
        ok("chatwoot-answers-its-version", bool(st["version"]), st["version"], "read")
        em, contact_id, conv = new_customer(cw, st, "a")
        s, m = customer_says(cw, conv, "Hello, where is my order #1042?")
        ok("a-customer-message-is-created-through-the-api", s == 200 and m["message_type"] == 0, s, "write", ["the customer"])

        # ── WEBHOOKS: what Chatwoot really sends ───────────────────────────────────────────────────────────
        def mine(path, kind=None, pred=None):
            out = []
            for d in rcv.deliveries:
                if d["path"] != path:
                    continue
                try:
                    j = json.loads(d["body"])
                except ValueError:
                    continue
                if (kind is None or j.get("event") == kind) and (pred is None or pred(j)):
                    out.append((d, j))
            return out

        t0 = time.time()
        while time.time() - t0 < 40 and not (mine("/account", "message_created") and mine("/inbox", "message_created")):
            time.sleep(0.3)
        acc, inb = mine("/account", "message_created"), mine("/inbox", "message_created")
        ok("message_created-reaches-both-the-account-webhook-and-the-inbox-webhook", bool(acc) and bool(inb), f"{len(acc)} account, {len(inb)} inbox", "webhook")
        if not acc or not inb:
            raise RuntimeError("no webhook delivery arrived (is SAFE_FETCH_ALLOW_PRIVATE_NETWORK set and host.docker.internal reachable?)")
        d, j = acc[0]
        h = d["headers"]
        ev.fact("chatwoot_webhook_headers", sorted(k for k in h if k.startswith("x-chatwoot") or k in ("content-type", "user-agent")))
        ts, sig = h.get("x-chatwoot-timestamp", ""), h.get("x-chatwoot-signature", "")
        want = "sha256=" + hmac.new(st["webhook_secret"].encode(), ts.encode() + b"." + d["body"], hashlib.sha256).hexdigest()
        ok("signature-is-sha256-hmac-over-timestamp-dot-body", hmac.compare_digest(want, sig), "scheme recomputed independently of the verifier", "webhook")
        ok("timestamp-is-epoch-seconds-and-a-delivery-id-is-sent", ts.isdigit() and len(ts) == 10 and abs(int(ts) - d["at"]) < 60 and len(h.get("x-chatwoot-delivery", "")) == 36, f"{ts} {h.get('x-chatwoot-delivery', '')[:8]}", "webhook")
        ok("the-repo-verifier-accepts-the-real-delivery-and-the-route-answers-200", verify_chatwoot(st["webhook_secret"], d["body"], h, d["at"]).ok and d["answered"] == 200, d["answered"], "webhook")
        di, ji = inb[0]
        ok("the-inbox-webhook-is-signed-the-same-way-with-the-channels-own-secret", verify_chatwoot(st["inbox_secret"], di["body"], di["headers"], di["at"]).ok and di["answered"] == 200
           and not verify_chatwoot(st["webhook_secret"], di["body"], di["headers"], di["at"]).ok, di["answered"], "webhook")
        ev.fact("chatwoot_secrets_are_per_webhook", "the account webhook and the API inbox each carry their own secret; one secret per provider name in the inbox config is not enough when both are used")
        tampered = verify_chatwoot(st["webhook_secret"], d["body"] + b" ", h, d["at"])
        stale = verify_chatwoot(st["webhook_secret"], d["body"], h, d["at"] + 3600)
        wrong = verify_chatwoot("another-secret", d["body"], h, d["at"])
        ok("tampered-stale-and-wrong-secret-are-each-refused", not tampered.ok and not stale.ok and not wrong.ok, f"{tampered.reason}; {stale.reason}; {wrong.reason}", "webhook")

        def post_back(path, body, headers):
            req = urllib.request.Request(f"http://127.0.0.1:{st['hook_port']}{path}", method="POST", data=body, headers={k: v for k, v in headers.items() if k.startswith("x-") or k == "content-type"})
            try:
                return urllib.request.urlopen(req, timeout=10).status
            except urllib.error.HTTPError as e:
                return e.code
        before = inbox_acc.count("chatwoot")
        ok("re-delivery-of-the-captured-request-is-deduplicated-by-the-delivery-id", post_back("/account", d["body"], h) == 200 and inbox_acc.count("chatwoot") == before, f"stored {before} -> {inbox_acc.count('chatwoot')}", "webhook")
        ok("an-unsigned-post-is-refused-and-stores-nothing", post_back("/account", d["body"], {"content-type": "application/json"}) == 401 and inbox_acc.count("chatwoot") == before, "", "webhook")
        forged = dict(h)
        forged["x-chatwoot-signature"] = "sha256=" + "0" * 64
        ok("a-forged-signature-is-refused-and-stores-nothing", post_back("/account", d["body"], forged) == 401 and inbox_acc.count("chatwoot") == before, "", "webhook")
        ev.fact("chatwoot_signature_when_no_secret", "from lib/webhooks/trigger.rb in the running image: headers are added only `if @secret.present?`; a webhook without a secret is sent unsigned, which the verifier refuses (fails closed)")

        # ── the inbound pipeline: events -> inbox -> mapper ─────────────────────────────────────────────────────────
        inbound = []
        suppressed = []

        def handler(claim):
            dd = json.loads(claim.event.body)
            rec = map_message_created(dd)
            if rec:
                inbound.append(rec)
        # events beyond message_created are in the inbox too (conversation_created / updated / status_changed)
        customer_says(cw, conv, "STOP")
        t0 = time.time()
        while time.time() - t0 < 30 and not mine("/account", "message_created", lambda j: j.get("content") == "STOP"):
            time.sleep(0.3)
        stats = inbox_acc.process(handler, "harness")
        types = sorted({e.event_type for e in inbox_acc.events})
        ev.fact("event_types_seen_in_the_account_inbox", types)
        got = [r for r in inbound]
        ok("the-inbound-mapper-yields-the-customers-messages-only", {r["text"] for r in got} >= {"Hello, where is my order #1042?", "STOP"} and all(r["email"] == em for r in got), [r["text"][:20] for r in got], "webhook", ["the customer"])
        ok("the-pipeline-completed-every-event-it-claimed", stats["failed"] == 0 and stats["dead"] == 0 and stats["done"] >= 2, stats, "webhook")

        # ── the boundary: a world with the real Chatwoot behind it ──────────────────────────────────────────────
        from tests.outbound_world import World, binding
        from agentic_os.integration.outbound import OutboundBoundary   # noqa: F401
        from runtime_contracts.integration import ConnectivityMode, HolderKind, StandingGrantTerms
        cwb.install()

        class CwWorld(World):
            base = st["base_url"]
            def __init__(self, root):
                self.cw_base, self.cw_token = st["base_url"], st["token"]
                self.made = []
                super().__init__(root)
                self.bindings.put(binding("b-support", "chatwoot", ConnectivityMode.SELF_HOSTED, holder_kind=HolderKind.OPERATOR), actor="owner")
                self.secrets.d["ref/b-support"] = st["token"]
                self.adapters["chatwoot"] = self._cw
                for m in cwb.manifests():
                    self.registry.register(m, self.boundary.handlers()[m.name])

            def _cw(self, b, cred):
                a = cwb.ChatwootQualAdapter(self.mint, base_url=self.cw_base, credential=cred, account_id=st["account_id"], timeout=15, sleep=lambda s: time.sleep(s))
                self.made.append(a)
                return a

            def calls(self):
                return [c for a in self.made for c in a.calls]
        w = CwWorld(tempfile.mkdtemp(prefix="aosreal-cwworld-"))
        w.consent.grant(T, em, "web_chat", "service", source="chat", evidence_ref="conversation-1", captured_via="b-support")
        g = "g-support"
        b = w.bindings.get(T, "b-support")
        w.bindings.grant(StandingGrantTerms(grant_id=g, tenant=T, binding_id="b-support", binding_fingerprint=b.authority_fingerprint(), operations=(cwb.NOTE_OP, cwb.STATUS_OP),
                                            spend_limit_minor=0, currency="USD", expires_at="2027-03-01T00:00:00Z", granted_by="owner", max_calls=50), actor="owner")

        # private note through the boundary: waits for a person, then lands as a PRIVATE message
        note = dict(binding_id="b-support", conversation_ref=str(conv), text="Draft for the team: check the order #1042 and confirm the carrier.", idempotency_key="k-note-1")
        r = w.call(cwb.NOTE_OP, note)
        n0 = len(cw.messages(conv))
        ok("note-waits-for-a-person-and-chatwoot-is-unchanged", r.status is GatewayStatus.PENDING_APPROVAL and len(cw.messages(conv)) == n0, r.status.value, "write")
        w.approve(note)
        r = w.call(cwb.NOTE_OP, note)
        msgs = cw.messages(conv)
        notes = [m for m in msgs if (m.get("content_attributes") or {}).get("aos_token")]
        ok("approved-note-is-one-private-message-read-back-from-chatwoot", r.output["state"] == "sent" and len(notes) == 1 and notes[0]["private"] is True and notes[0]["content"].startswith("Draft for the team")
           and str(notes[0]["id"]) == r.output["provider_ref"], [(m["id"], m["private"]) for m in notes], "write")
        ok("no-customer-visible-message-was-created-by-the-note", not [m for m in msgs if m["message_type"] == 1 and not m["private"]], "", "write")
        n1 = len(cw.messages(conv))
        w.call(cwb.NOTE_OP, note)
        ok("replay-of-the-note-key-sends-nothing-more", len(cw.messages(conv)) == n1, "", "write")
        # Chatwoot has no idempotency of its own
        a1 = cw.call("POST", f"/conversations/{conv}/messages", {"content": "dup probe", "message_type": "outgoing", "private": True, "source_id": "same-source"})[1]
        a2 = cw.call("POST", f"/conversations/{conv}/messages", {"content": "dup probe", "message_type": "outgoing", "private": True, "source_id": "same-source"})[1]
        ok("chatwoot-does-not-dedupe-on-source-id", a1["id"] != a2["id"], f"two messages {a1['id']}, {a2['id']}", "write")
        ev.difference("idempotency", "(no Chatwoot simulator existed in this branch)", "a repeated source_id makes a second message; source_id and content_attributes are stored and returned", "chatwoot_boundary.py: reconcile by content_attributes.aos_token; the boundary's outbox is the only duplicate protection")

        # a customer-visible reply: consent first, then approval, then read back
        reply = dict(binding_id="b-support", subject=em, channel="web_chat", purpose="service", body="Hi, your order #1042 shipped today.", idempotency_key="k-reply-1", lead_ref=str(conv))
        r = w.send(reply)
        ok("reply-waits-for-a-person-and-nothing-is-visible-to-the-customer", r.status is GatewayStatus.PENDING_APPROVAL and not [m for m in cw.messages(conv) if m["message_type"] == 1 and not m["private"]], r.status.value, "write")
        w.approve(reply)
        r = w.send(reply)
        pub = [m for m in cw.messages(conv) if m["message_type"] == 1 and not m["private"] and m["content"].startswith("Hi, your order")]
        ok("approved-reply-is-one-public-outgoing-message-read-back", r.output["state"] == "sent" and len(pub) == 1 and pub[0]["source_id"] and str(pub[0]["id"]) == r.output["provider_ref"], [(m["id"], m["private"]) for m in pub], "write")
        # the customer's STOP (seen above through the real webhook) becomes a suppression BEFORE any further reply
        stop_events = [r_ for r_ in inbound if r_["text"].strip().upper() == "STOP"]
        for r_ in stop_events:
            w.consent.suppress(T, r_["email"], "web_chat", reason="customer wrote STOP", source="chatwoot_webhook", evidence_ref=f"message-{r_['message_id']}")
        reply2 = dict(reply, body="Anything else?", idempotency_key="k-reply-2")
        w.send(reply2)
        w.approve(reply2)
        n0 = len(cw.messages(conv))
        r = w.send(reply2)
        ok("after-STOP-a-reply-is-refused-even-with-an-approval-and-nothing-reaches-chatwoot", len(cw.messages(conv)) == n0 and r.output["state"] in ("refused", "failed"), f"{r.output['state']}/{r.output.get('code')}", "write")

        # status changes
        st1 = dict(binding_id="b-support", conversation_ref=str(conv), status="resolved", idempotency_key="k-status-1", grant_id=g)
        r = w.call(cwb.STATUS_OP, st1)
        ok("status-change-under-a-terms-grant-is-read-back-as-resolved", r.output["state"] == "sent" and cw.status(conv) == "resolved", cw.status(conv), "write")
        t0 = time.time()
        while time.time() - t0 < 30 and not mine("/account", "conversation_status_changed"):
            time.sleep(0.3)
        ok("chatwoot-sends-conversation_status_changed-for-it", bool(mine("/account", "conversation_status_changed")), "", "webhook")
        w.call(cwb.STATUS_OP, dict(st1, status="open", idempotency_key="k-status-2"))
        ok("status-back-to-open", cw.status(conv) == "open", cw.status(conv), "write")
        n0 = len(w.calls())
        r = w.call(cwb.STATUS_OP, dict(st1, status="bogus", idempotency_key="k-status-3"))
        ok("an-invalid-status-is-refused-before-any-request", r.output["state"] == "failed" and len(w.calls()) == n0 and cw.status(conv) == "open", r.output["state"], "write")
        raw_bogus = cw.call("POST", f"/conversations/{conv}/toggle_status", {"status": "bogus"})[0]
        ev.fact("chatwoot_answer_to_an_invalid_status", raw_bogus)
        ev.difference("invalid status", "(no simulator)", f"HTTP {raw_bogus} Internal Server Error: a 5xx for a client mistake, which an adapter would read as 'outcome unknown'", "chatwoot_boundary.py checks the status before the request")
        r = w.call(cwb.STATUS_OP, dict(st1, conversation_ref="999999", idempotency_key="k-status-4"))
        ok("a-conversation-that-does-not-exist-is-404-failed-definitely", r.output["state"] == "failed" and r.output["code"] == "rejected", (w.row(dict(st1, conversation_ref="999999", idempotency_key="k-status-4")) or {}).get("last_error", "")[:80], "write")

        # unknown outcome: the connection is cut in the middle of a real call
        w.cw_base = f"http://127.0.0.1:{proxy.port}"
        n2 = dict(note, text="Second draft", idempotency_key="k-note-2", grant_id=g)
        proxy.arm("drop_after_forward", 1)
        r = w.call(cwb.NOTE_OP, n2)
        held = [m for m in cw.messages(conv) if m["content"] == "Second draft"]
        ok("connection-cut-after-chatwoot-did-the-work-is-unknown-outcome", r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and len(held) == 1, f"{r.error[:30]} chatwoot_holds={len(held)}", "write")
        n0 = len(proxy.log)
        w.call(cwb.NOTE_OP, n2)
        rc = w.boundary.reconcile(T, w.eid(n2))
        ok("unknown-outcome-is-not-resent-and-reconcile-finds-the-message-by-its-token", len(proxy.log) >= n0 and len([m for m in cw.messages(conv) if m["content"] == "Second draft"]) == 1 and rc["state"] == "confirmed"
           and rc.get("provider_ref") == str(held[0]["id"]), f"{rc['state']} {(w.row(n2) or {}).get('last_error', '')}", "read,write")
        n3 = dict(note, text="Third draft", idempotency_key="k-note-3", grant_id=g)
        proxy.arm("drop_before_forward", 1)
        r = w.call(cwb.NOTE_OP, n3)
        rc = w.boundary.reconcile(T, w.eid(n3))
        ok("connection-cut-before-chatwoot-saw-it-reconciles-to-absent", r.error.startswith("outcome_unknown:") and rc["state"] == "failed" and rc.get("code") == "absent_at_reconcile"
           and not [m for m in cw.messages(conv) if m["content"] == "Third draft"], f"{rc['state']}/{rc.get('code')}", "read")
        released = w.boundary.release_for_retry(T, w.eid(n3), actor="person:owner", reason="real-service run: cut before Chatwoot saw it")
        r = w.call(cwb.NOTE_OP, n3)
        ok("a-person-released-retry-makes-exactly-one-message", released and r.output["state"] == "sent" and len([m for m in cw.messages(conv) if m["content"] == "Third draft"]) == 1, r.output.get("state"), "write")
        w.cw_base = st["base_url"]

        # auth failure and the kill switch
        w.secrets.d["ref/b-support"] = "not-a-token"
        r = w.call(cwb.NOTE_OP, dict(note, text="never", idempotency_key="k-note-4", grant_id=g))
        ok("a-wrong-token-is-a-definite-failure-and-writes-nothing", r.output["state"] == "failed" and r.output["code"] == "rejected" and not [m for m in cw.messages(conv) if m["content"] == "never"], (w.row(dict(note, idempotency_key="k-note-4")) or {}).get("last_error", "")[:80], "write")
        ev.fact("chatwoot_answer_to_a_wrong_token", cw.call("GET", "/conversations", token="nope")[0])
        w.secrets.d["ref/b-support"] = st["token"]
        w.boundary.kill(T, actor="person:owner", reason="real-service run")
        n0 = len(cw.messages(conv))
        w.call(cwb.NOTE_OP, dict(note, text="halted", idempotency_key="k-note-5", grant_id=g))
        ok("kill-switch-keeps-the-note-out-of-chatwoot", len(cw.messages(conv)) == n0, "", "write")

        # what Chatwoot does when OUR receiver fails (the inbox webhook): marks the message failed, does not retry
        em2, _c2, conv2 = new_customer(cw, st, "b")
        rcv.force["/inbox"] = [(b"Receiver failure probe", 500)]
        t0 = time.time()
        _, m2 = customer_says(cw, conv2, "Receiver failure probe")
        time.sleep(15)
        seen = [x for x in rcv.deliveries if x["path"] == "/inbox" and b"Receiver failure probe" in x["body"] and json.loads(x["body"]).get("event") == "message_created"]
        later = sorted({json.loads(x["body"]).get("event") for x in rcv.deliveries if x["path"] == "/inbox" and b"Receiver failure probe" in x["body"]})
        after = [m for m in cw.messages(conv2) if m["content"] == "Receiver failure probe"][0]
        ev.fact("chatwoot_after_the_receiver_answered_500", {"message_created_delivery_attempts_in_15s": len(seen), "other_events_that_followed": later, "message_status_afterwards": after.get("status"), "external_error": (after.get("content_attributes") or {}).get("external_error", "")[:120]})
        ok("chatwoot-does-not-retry-a-failed-webhook-delivery", len(seen) == 1 and seen[0]["answered"] == 500, f"{len(seen)} attempt(s); message status {after.get('status')}", "webhook")
        ev.difference("failed webhook delivery", "(assumed redelivery by the provider)", f"{len(seen)} attempt, no retry; the message is marked `{after.get('status')}`", "the inbox answers 2xx only after a durable commit; a missed event is not redelivered, so a periodic read of conversations is the repair path")
        ev.difference("webhook to a private address", "(assumed deliverable)", "refused by Chatwoot's SSRF guard unless SAFE_FETCH_ALLOW_PRIVATE_NETWORK=true (the message gets content_attributes.external_error)", "compose.chatwoot.yml sets it for this loopback receiver; a self-hosted deployment needs the same or a public receiver")
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ev.check("chatwoot-run-completed", False, f"{type(e).__name__}: {e}")
    finally:
        ev.save(out_path)
        rcv.close()
        proxy.close()
    return 0 if all(c["ok"] for c in ev.checks) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
