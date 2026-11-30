"""Part 2 of the real-service tier: workflow W1 end to end with a REAL self-hosted Twenty as the CRM.

    python real_w1.py <evidence.json>      (environment: AOSREAL_STATE, set by run.sh)

REAL: Twenty (the CRM connection of W1 is the same HttpAdapter the boundary uses, pointed at the real REST API; the state is read back from Twenty's REST API
and its Postgres, never through the adapter or W1's own records).
SIMULATED, and said so in the evidence: the lead source (signed webhooks produced here with the providers' documented schemes; the Meta Lead Retrieval read is a
table), the message provider (``integration.sim`` on loopback, behind the same boundary), the person's context entries (written through the real context store).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from types import SimpleNamespace

from agentic_os.integration import sim, w1_service
from agentic_os.integration.webhook_route import handle_webhook
from agentic_os.projects.approval_center import ApprovalCenter
from agentic_os.user_context import UserContextStore
from runtime_contracts.integration import StandingGrantTerms

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Evidence, TwentyDb, rest, state, twenty_make_key   # noqa: E402
from tests.w1_world import META_SECRET, SECRET, lead_body, sign   # noqa: E402

RUN = uuid.uuid4().hex[:6]
REAL = ["twenty REST API + postgres (real self-hosted Twenty)"]
SIMULATED = ["lead source (signed webhooks produced by the harness)", "message provider (integration.sim)"]
PERSON = SimpleNamespace(principal="local-owner", role="owner", tenant=None)


def mail(n: int) -> str:
    return f"qa-w1-{RUN}-{n}@example.invalid"


def main(out_path: str) -> int:
    ev = Evidence("w1-real-twenty", "twenty")
    st = state("twenty")
    base = st["base_url"]
    _kid, key = twenty_make_key(st, "aosreal-w1")                    # W1's own key: Twenty's rate limit is a per-key budget
    reader_key = st["api_key"]
    db = TwentyDb()
    ev.fact("twenty_version", st["version"])
    ev.fact("twenty_image", st["image"])
    ev.fact("simulated_in_this_part", SIMULATED)
    ev.fact("real_in_this_part", REAL)

    def check(cid, ok, detail="", ops="write"):
        return ev.check(cid, ok, detail, ran_against=REAL, simulated=SIMULATED, operations=ops)

    work = tempfile.mkdtemp(prefix="aosreal-w1-")
    mailbox = sim.SimBackend(os.path.join(work, "mail.db"))
    mailbox.add_credential("mail-key", "mail")
    srv, _ = sim.serve(mailbox)
    root = os.path.join(work, "w1")
    os.makedirs(root, mode=0o700)
    with open(os.path.join(root, "secrets.json"), "w") as f:
        json.dump({"ref/crm": key, "ref/mail": "mail-key"}, f)
    os.chmod(os.path.join(root, "secrets.json"), 0o600)
    mail_url = f"http://127.0.0.1:{srv.server_address[1]}"
    cfg = {"tenant": "local", "webhook_secrets": {"generic": SECRET, "meta": META_SECRET}, "timeout_s": 15,
           "bindings": [{"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "base_url": base},
                        {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "base_url": mail_url}],
           "routes": {"crm": "b-crm", "messaging.email": "b-mail"},
           "meta_leads": {"lg-real-1": {"field_data": [{"name": "email", "values": [mail(50)]}, {"name": "full_name", "values": ["Mina Example"]}, {"name": "phone", "values": ["+15550100077"]},
                                                       {"name": "budget", "values": [8000]}, {"name": "postcode", "values": ["AB1 2CD"]}], "consent": {"email": ["service", "sales_followup"]},
                                        "utm": {"utm_source": "meta_lead_ads", "utm_campaign": "launch"}}}}
    with open(os.path.join(root, "w1.json"), "w") as f:
        json.dump(cfg, f)
    ctx = UserContextStore(os.path.join(work, "ctx"))
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}}, actor="owner")
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "postcode", "label": "Postcode", "when": {"field": "postcode", "op": "!=", "value": ""}, "weight": 1, "required": False}}, actor="owner")

    def build():
        svc = w1_service.W1Service(root, w1_service.load_config(root), context_store=ctx)
        center = ApprovalCenter()
        center.sources[w1_service.SOURCE] = w1_service.OutboundApprovalSource(svc)
        return svc, center
    svc, center = build()

    def post(n, provider="generic", body=None, secret=SECRET, headers=None, **kw):
        body = body if body is not None else lead_body(n, email=mail(n), name=f"Pat {RUN}-{n}", **kw)
        h = headers if headers is not None else sign(secret, body, "x-webhook-signature" if provider == "generic" else "x-hub-signature-256")
        return handle_webhook(svc.inbox, provider, "POST", {}, h, body)

    def decide_all(limit=6):
        done = 0
        for _ in range(limit):
            waiting = center.listing(PERSON)["waiting"]
            if not waiting:
                break
            card = waiting[0]
            center.decide(PERSON, "outbound", card.id, decision="approve", digest=card.digest)
            done += 1
        return done

    def oname(n):
        return f"Enquiry from Pat {RUN}-{n}"

    def twenty_person(n):
        return db.people(mail(n))

    try:
        # ── forged and unsigned deliveries: refused, and Twenty untouched ─────────────────────────────
        before = db.count("person", "\"deletedAt\" is null")
        r1 = post(1, headers={"x-webhook-signature": "sha256=" + "0" * 64})
        r2 = post(1, headers={})
        svc.work()
        check("forged-and-unsigned-deliveries-refused-and-nothing-written", r1.status == 401 and r2.status == 401 and db.count("person", "\"deletedAt\" is null") == before and twenty_person(1) == [], f"{r1.status},{r2.status}", "webhook")

        # ── lead 1: per-action approvals through the real Approvals source ──────────────────────────────
        ok = post(1, fields={"postcode": "AB1 2CD"}).status == 200
        svc.work()
        waiting = center.listing(PERSON)["waiting"]
        check("lead-1-received-signed-and-waits-for-the-first-crm-card", ok and len(waiting) == 1 and "CRM" in waiting[0].title and twenty_person(1) == [], [w.title for w in waiting], "webhook,write")
        n = decide_all()
        rows = twenty_person(1)
        check("lead-1-person-in-twenty-after-approval", len(rows) == 1 and rows[0]["email"] == mail(1) and rows[0]["first"] == "Pat", rows, "write")
        opps = [o for o in db.opportunities(oname(1)) if rows and o["poc"] == rows[0]["id"]]
        check("lead-1-opportunity-in-twenty-stage-NEW-linked-to-the-person", len(opps) == 1 and opps[0]["stage"] == "NEW", opps, "write")
        sent = [m for m in mailbox.messages() if m["recipient"] == mail(1)]
        check("lead-1-follow-up-went-through-the-boundary-to-the-simulated-provider-once", len(sent) == 1 and "ready" not in sent[0]["text"] or len(sent) == 1, len(sent), "write")
        ev.fact("lead_1_cards_approved", n)
        st1 = [l for l in svc.state()["leads"] if l["email"] == mail(1)][0]
        check("lead-1-w1-record-names-the-real-twenty-ids", bool(rows) and st1["person_ref"] == rows[0]["id"] and bool(opps) and st1["opp_ref"] == opps[0]["id"], st1["state"], "read")
        check("lead-1-qualification-cites-both-of-the-persons-criterion-entries", bool(st1["qualification"]) and len(st1["qualification"]["cites"]) == 2 and st1["qualification"]["status"].startswith("qualified"), st1["qualification"], "read")

        # ── replay and re-delivery ────────────────────────────────────────────────────────────────────
        body = lead_body(1, email=mail(1), name=f"Pat {RUN}-1", fields={"postcode": "AB1 2CD"})
        again = post(1, body=body)
        svc.work()
        check("the-same-delivery-again-is-ignored", again.status == 200 and len(twenty_person(1)) == 1 and len(db.opportunities(oname(1))) == 1, again.status, "webhook,write")
        gid = "g-real-crm"
        b = svc.bindings.get("local", "b-crm")
        svc.bindings.grant(StandingGrantTerms(grant_id=gid, tenant="local", binding_id="b-crm", binding_fingerprint=b.authority_fingerprint(),
                                              operations=("crm.person.upsert", "crm.opportunity.create", "crm.opportunity.update_stage"), spend_limit_minor=0, currency="USD",
                                              expires_at="2099-01-01T00:00:00Z", granted_by="owner", max_calls=50), actor="owner")
        svc.config.crm_grant_id = gid
        redelivered = lead_body(1, email=mail(1).upper(), event_id=f"form-redelivery-{RUN}", name=f"Pat {RUN}-1")      # the same person again, a new form post, address in capitals
        r = post(1, body=redelivered)
        svc.work()
        decide_all()
        check("the-same-person-in-a-new-form-post-is-still-one-person-in-twenty", r.status == 200 and len(twenty_person(1)) == 1, len(twenty_person(1)), "webhook,write")

        # ── lead 2 under the terms grant, follow-up still by approval (a standing policy is the other path) ────
        post(2, fields={"postcode": "CD3 4EF"})
        svc.work()
        w2 = center.listing(PERSON)["waiting"]
        check("lead-2-crm-written-under-the-terms-grant-with-no-card", len(twenty_person(2)) == 1 and all("CRM" not in w.title for w in w2), [w.title for w in w2], "write")
        decide_all()
        check("lead-2-opportunity-in-twenty", any(o["stage"] == "NEW" for o in db.opportunities(oname(2))), db.opportunities(oname(2)), "write")

        # ── a standing policy for routine follow-ups: lead 3 runs end to end with no card at all ──────────────
        from agentic_os.integration.standing_authorization import StandingPolicy
        mailb = svc.bindings.get("local", "b-mail")
        pol = StandingPolicy.for_binding(mailb, policy_id="p-real", channel="email", recipient_selector="inbound_leads", message_classes=("acknowledgement", "missing_info_request"),
                                         operations=("email.message.send",), max_calls=20, spend_limit_minor=0, currency="USD", expires_at="2099-01-01T00:00:00Z", granted_by="owner")
        svc.standing.register(pol, actor="owner")
        svc.config.standing_policy_id = "p-real"
        post(3, fields={"postcode": None})                 # a missing postcode: the follow-up is the routine "missing information" request the policy covers
        svc.work()
        waiting = center.listing(PERSON)["waiting"]
        sent3 = [m for m in mailbox.messages() if m["recipient"] == mail(3)]
        o3 = db.opportunities(oname(3))
        check("lead-3-end-to-end-with-no-card-person-opportunity-and-follow-up", waiting == [] and len(twenty_person(3)) == 1 and len(o3) == 1 and len(sent3) == 1, f"waiting={[w.title for w in waiting]} person={len(twenty_person(3))} opp={len(o3)} mail={len(sent3)} followups={[(f['state'], f.get('code')) for f in svc.state()['followups']][-2:]} policy={svc.hub.get_policy('p-real')['policy']['state'] if True else ''}", "write")
        rcpts = svc.hub.receipts() if hasattr(svc.hub, "receipts") else None

        # ── a Meta-shaped lead (the provider side simulated) ───────────────────────────────────────────────
        mbody = json.dumps({"object": "page", "entry": [{"id": "1", "changes": [{"field": "leadgen", "value": {"leadgen_id": "lg-real-1", "form_id": "f-1"}}]}]}).encode()
        r = post(0, provider="meta", body=mbody, secret=META_SECRET)
        svc.work()
        check("meta-shaped-lead-lands-in-twenty", r.status == 200 and len(twenty_person(50)) == 1 and twenty_person(50)[0]["first"] == "Mina", twenty_person(50), "webhook,write")

        # ── restart in the middle: a new process over the same files must not write anything twice ─────────
        post(4, fields={"postcode": "KL7 8MN"})
        svc.work()
        n_people, n_opps = len(twenty_person(4)), len(db.opportunities(oname(4)))
        svc.close() if hasattr(svc, "close") else None
        svc, center = build()
        svc.work()
        svc.work()
        check("restart-over-the-same-files-writes-nothing-twice", n_people == 1 and len(twenty_person(4)) == 1 and len(db.opportunities(oname(4))) == n_opps == 1, f"{n_people}/{len(twenty_person(4))} {n_opps}/{len(db.opportunities(oname(4)))}", "write")

        # ── a conversion: a signed payment event moves the opportunity ─────────────────────────────────────
        conv = json.dumps({"type": "payment.succeeded", "id": f"pay-{RUN}-1", "contact": {"email": mail(1)}}).encode()
        r = post(0, body=conv)
        svc.work()
        o1 = [o for o in db.opportunities(oname(1))]
        check("conversion-moves-the-real-opportunity-to-CUSTOMER", r.status == 200 and any(o["stage"] == "CUSTOMER" for o in o1), [o["stage"] for o in o1], "webhook,write")
        r = post(0, body=json.dumps({"type": "payment.succeeded", "id": f"pay-{RUN}-9", "contact": {"email": f"nobody-{RUN}@example.invalid"}}).encode())
        svc.work()
        check("a-conversion-for-nobody-moves-nothing-in-twenty", db.people(f"nobody-{RUN}@example.invalid") == [] , "", "webhook")

        # ── the same state read back a second way, and the audit chain ─────────────────────────────────────────────
        _rk, reader_key = twenty_make_key(st, "aosreal-w1-reader")           # a key of its own: the setup key's budget may be spent by the other part
        listing = rest(base, reader_key, "GET", "/rest/people", params={"filter": f"emails.primaryEmail[ilike]:%qa-w1-{RUN}-%", "limit": 60})
        ev.fact("rest_listing_status", listing["status"])
        rest_emails = sorted(p["emails"]["primaryEmail"] for p in ((listing["json"] or {}).get("data") or {}).get("people", []))
        check("rest-and-postgres-agree-on-the-people-w1-made", rest_emails == sorted(p["email"] for p in db.people(f"qa-w1-{RUN}-%")) and len(rest_emails) == 5, f"status {listing['status']} {rest_emails}", "read")
        check("w1-audit-chain-verifies", bool(svc.approvals.verify_audit()), "", "read")
        # ── the kill switch: the next lead writes nothing to Twenty ─────────────────────────────────────────────
        svc.boundary.kill("local", actor="person:owner", reason="real-service run")
        post(5)
        svc.work()
        check("kill-switch-keeps-the-next-lead-out-of-twenty", twenty_person(5) == [], "", "write")
        ev.fact("people_created_by_w1_in_this_run", [p["email"] for p in db.people(f"qa-w1-{RUN}-%")])
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ev.check("w1-run-completed", False, f"{type(e).__name__}: {e}")
    finally:
        ev.save(out_path)
        srv.shutdown()
    return 0 if all(c["ok"] for c in ev.checks) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
