"""Part 1 of the real-service tier: the outbound boundary and its HTTP adapter against a REAL self-hosted Twenty (REST), with synthetic data.

    python real_twenty.py <evidence.json>      (environment: AOSREAL_STATE, set by run.sh; PYTHONPATH with the worktree and runtime-contracts)

REAL: Twenty's REST API (server, worker, Postgres and Redis run in this project's containers), read back independently through urllib and psql.
SIMULATED (and labelled so in the evidence): the message provider (``integration.sim`` on loopback). Records are synthetic (example.invalid).
Every check lists which service and which kinds of operation it ran against.
"""
from __future__ import annotations

import collections
import concurrent.futures as cf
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
from agentic_os.integration import sim
from agentic_os.integration.adapters import HttpAdapter
from agentic_os.integration.outbox import Effect
from tests.outbound_world import T, World, crm_grant

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Evidence, FaultProxy, HookReceiver, TwentyDb, rest, state, twenty_make_key, twenty_revoke_key   # noqa: E402

RUN = uuid.uuid4().hex[:6]
REAL = ["twenty REST API (real self-hosted Twenty)"]


class RealWorld(World):
    """The outbound world of the tests with the CRM connection's adapter speaking to the real Twenty (directly or through the fault proxy)."""

    def __init__(self, root, twenty_base: str, key: str, mail_base: str) -> None:
        self.twenty_base, self.key, self.mail_base, self.timeout = twenty_base, key, mail_base, 15.0
        self.made: list = []
        self.slept: list = []
        super().__init__(root)
        self.secrets.d["ref/b-crm"] = key                                    # the real API key; the other connections keep their simulated keys

    def _factory(self, provider):
        if provider == "twenty":
            def make(b, cred):
                a = HttpAdapter(self.mint, provider="twenty", base_url=self.twenty_base, credential=cred, timeout=self.timeout, sleep=self._sleep)
                self.made.append(a)
                return a
            return make
        if provider in ("gmail", "whatsapp_business"):
            return lambda b, cred: HttpAdapter(self.mint, provider=provider, base_url=self.mail_base, credential=cred)
        return super()._factory(provider)

    def _sleep(self, s: float) -> None:
        self.slept.append(s)
        time.sleep(s)

    def calls(self, since: int = 0) -> list:
        return [c for a in self.made for c in a.calls][since:]


class Ctx:
    def __init__(self, ev, w, db, proxy, st):
        self.ev, self.w, self.db, self.proxy, self.st = ev, w, db, proxy, st
        self.base, self.key = st["base_url"], st["api_key"]
        self.g = crm_grant(w)

    def fresh_key(self, name: str) -> str:
        """A new API key for the adapter: Twenty's rate limit is a per-key bucket (about 100 requests, refilled at about 100 a minute), so each part gets its own."""
        self.w.clock.t += 120                                              # the world's clock is a fixed fake: let the provider-policy window (30 effects a minute) slide
        _kid, tok = twenty_make_key(self.st, f"aosreal-{name}")
        self.w.key = tok
        self.w.secrets.d["ref/b-crm"] = tok
        return tok

    def admin(self, method, path, body=None, **kw):                       # independent of the adapter
        return rest(self.base, self.key, method, path, body, **kw)

    def ok(self, *a, **kw):
        kw.setdefault("ran_against", REAL)
        return self.ev.check(*a, **kw)


def email(tag: str) -> str:
    return f"qa-{RUN}-{tag}@example.invalid".lower()


def person_args(tag, key, *, grant="", first="Pat", mail="", phone="+15550100001"):
    a = dict(binding_id="b-crm", email=mail or email(tag), first=first, last=f"Example-{tag}", phone=phone, idempotency_key=key, source="newsletter")
    if grant:
        a["grant_id"] = grant
    return a


def break_next_request_after_the_lookup(c: Ctx, mode: str) -> threading.Thread:
    """The adapter does a lookup (GET) and then a create (POST): let the lookup through and break the connection of the next request."""
    n0, stop = len(c.proxy.log), threading.Event()

    def watch():
        while not stop.is_set():
            if len(c.proxy.log) > n0:
                c.proxy.arm(mode, 1)
                return
            time.sleep(0.0005)
    t = threading.Thread(target=watch, daemon=True)
    t.stop = stop.set                                                    # type: ignore[attr-defined]
    t.start()
    return t


# ───────────────────────────────────────────────────────────────────────────────────────────────────────
def read_side(c: Ctx):
    seeds = ("seed0", "seed1", "seed2")
    for tag in seeds:
        r = c.admin("POST", "/rest/people", {"name": {"firstName": "Seed", "lastName": tag}, "emails": {"primaryEmail": email(tag)}, "phones": {"primaryPhoneNumber": "+15550100010"}})
        assert r["status"] == 201, r
    ids = {t: c.admin("GET", "/rest/people", params={"filter": f"emails.primaryEmail[eq]:{email(t)}"})["json"]["data"]["people"][0]["id"] for t in seeds}
    assert c.admin("POST", "/rest/opportunities", {"name": f"Seed deal {RUN}", "stage": "SCREENING", "pointOfContactId": ids["seed0"]})["status"] == 201
    c.seed_ids = ids
    probe = HttpAdapter(c.w.mint, provider="twenty", base_url=c.base, credential=c.key)
    got = probe._find_person(email("seed1").upper())
    c.ok("read-person-by-email-in-any-case", bool(got) and got["id"] == ids["seed1"], got and got.get("id"), operations="read")
    opps = probe._find_opportunities(ids["seed0"], f"Seed deal {RUN}")
    c.ok("read-opportunity-by-contact-and-name", len(opps) == 1 and opps[0]["stage"] == "SCREENING", [o.get("stage") for o in opps], operations="read")
    from agentic_os.integrations.twenty import TwentyClient
    cl = TwentyClient(base_url=c.base, api_key=c.key)
    rows, cursor = cl.read_page("people", limit=2)
    more, _ = cl.read_page("people", limit=2, after=cursor) if cursor else ([], None)
    c.ok("repo-read-client-pages-people", len(rows) == 2 and bool(cursor) and len(more) >= 1, f"{len(rows)} then {len(more)}", operations="read")
    stages = {s: probe._call("GET", "/rest/opportunities", params={"limit": 60}, write=False)["data"]["opportunities"][0]["stage"] for s in ("sample",)}
    c.ev.fact("opportunity_stage_values_seen_on_a_real_record", sorted(stages.values()))


def approval_side(c: Ctx):
    c.fresh_key('approval_side')
    w, db = c.w, c.db
    a = person_args("appr", "k-appr-person")
    r = w.call("crm.person.upsert", a)
    c.ok("approval-person-waits-and-twenty-has-nothing", r.status is GatewayStatus.PENDING_APPROVAL and db.people(email("appr")) == [], r.status.value, operations="write")
    w.approve(a)
    r = w.call("crm.person.upsert", a)
    rows = db.people(email("appr"))
    c.ok("approval-person-created-once", r.output["state"] == "sent" and len(rows) == 1 and rows[0]["id"] == r.output["provider_ref"], rows, operations="write")
    p = rows[0]
    c.ok("approval-person-fields-read-back-from-postgres", (p["first"], p["last"], p["email"]) == ("Pat", "Example-appr", email("appr")) and p["phone"] == "5550100001" and p["calling"] == "+1",
         p, operations="write")
    c.ev.fact("phone_as_stored", {"sent": "+15550100001", "primaryPhoneNumber": p["phone"], "callingCode": p["calling"]})
    c.ev.difference("phone", "the simulator stored the string it was sent", "Twenty splits +15550100001 into calling code +1 and number 5550100001", "documented; the read-back compares the split form")
    raw = c.admin("POST", "/rest/people", {"name": {"firstName": "X", "lastName": "Y"}, "emails": {"primaryEmail": email("rawsrc")}, "source": "newsletter"})
    c.ok("schema-error-unknown-field-is-400-and-creates-nothing", raw["status"] == 400 and "source" in json.dumps(raw["json"]) and db.people(email("rawsrc")) == [], raw["json"], operations="write")
    c.ev.difference("person.source", "the adapter sent a `source` field and the simulator accepted it", "400 Object person doesn't have any \"source\" field", "adapters.py no longer sends it (the lead's source stays in W1's timeline); sim.py refuses unknown fields")

    o = dict(binding_id="b-crm", person_ref=p["id"], name=f"Enquiry {RUN} appr", stage="NEW", idempotency_key="k-appr-opp")
    pend = w.call("crm.opportunity.create", o).status is GatewayStatus.PENDING_APPROVAL
    w.approve(o)
    r = w.call("crm.opportunity.create", o)
    orow = db.opportunities(f"Enquiry {RUN} appr")
    c.ok("approval-opportunity-created-linked-to-the-person", pend and r.output["state"] == "sent" and len(orow) == 1 and orow[0]["stage"] == "NEW" and orow[0]["poc"] == p["id"], orow, operations="write")
    s1 = dict(binding_id="b-crm", opportunity_ref=orow[0]["id"], stage="MEETING", idempotency_key="k-appr-stage")
    w.call("crm.opportunity.update_stage", s1)
    w.approve(s1)
    r = w.call("crm.opportunity.update_stage", s1)
    c.ok("approval-stage-update", r.output["state"] == "sent" and db.opportunities(f"Enquiry {RUN} appr")[0]["stage"] == "MEETING", r.output.get("state"), operations="write")
    s2 = dict(binding_id="b-crm", opportunity_ref=orow[0]["id"], stage="WON", idempotency_key="k-appr-stage2")
    w.call("crm.opportunity.update_stage", s2)
    w.approve(s2)
    w.call("crm.opportunity.update_stage", s2)
    c.ok("workflow-stage-WON-lands-as-CUSTOMER", db.opportunities(f"Enquiry {RUN} appr")[0]["stage"] == "CUSTOMER", db.opportunities(f"Enquiry {RUN} appr")[0]["stage"], operations="write")
    c.ev.difference("opportunity stage vocabulary", "accepted WON and ENGAGED (the stages W1 uses)", "400 Invalid value; valid: NEW, SCREENING, MEETING, PROPOSAL, CUSTOMER",
                    "adapters.py TWENTY_STAGES map (ENGAGED->SCREENING, WON->CUSTOMER); a stage with no entry is refused before any request; sim.py enforces Twenty's values")
    bad = dict(binding_id="b-crm", opportunity_ref=orow[0]["id"], stage="LOST", idempotency_key="k-appr-stage3")
    w.call("crm.opportunity.update_stage", bad)
    w.approve(bad)
    n0 = len(w.calls())
    r = w.call("crm.opportunity.update_stage", bad)
    c.ok("schema-error-stage-without-an-equivalent-is-refused-before-any-request", r.output["state"] == "failed" and len(w.calls()) == n0, r.output.get("state"), operations="write")
    n0 = len(w.calls())
    w.call("crm.person.upsert", a)
    c.ok("replay-of-an-executed-key-sends-nothing", len(w.calls()) == n0 and len(db.people(email("appr"))) == 1, "no HTTP request for the replay", operations="write")
    c.p_appr = p


def grant_side(c: Ctx):
    a = person_args("terms", "k-terms-person", grant=c.g)
    r = c.w.call("crm.person.upsert", a)
    c.ok("terms-grant-person-written-without-a-card", r.output["state"] == "sent" and r.output["authority"]["kind"] == "terms_grant" and len(c.db.people(email("terms"))) == 1, r.output.get("authority"), operations="write")
    other = dict(person_args("terms2", "k-terms-person2", grant="g-not-granted"))
    r = c.w.call("crm.person.upsert", other)
    c.ok("a-grant-that-does-not-exist-writes-nothing", c.db.people(email("terms2")) == [], r.status.value, operations="write")


def legacy_client_side(c: Ctx):
    """The repository's older ``TwentyWriteClient`` (outreach path), against the same real Twenty, called directly under the explicit development opt-in (the client refuses to act
    otherwise): its find-or-create must not duplicate, whatever the case of the address. This is NOT the boundary path."""
    from agentic_os.dispatch_guard import direct_provider_opt_in
    from agentic_os.integrations.twenty_write import TwentyWriteClient
    key = c.fresh_key("legacy_client_side")
    cl = TwentyWriteClient(base_url=c.base, api_key=key, shadow=False)
    with direct_provider_opt_in("real-service qualification of the legacy Twenty write client (development profile, throwaway instance)"):
        first = cl.upsert_person(name="Lena Legacy", email=email("legacy"))
        second = cl.upsert_person(name="Lena Legacy", email=email("legacy").upper())
    rows = c.db.people(email("legacy"))
    c.ok("legacy-client-creates-the-person-once-and-finds-it-again-in-another-case", first.get("created") is True and second.get("created") is False and len(rows) == 1 and (second.get("person") or {}).get("id") == rows[0]["id"],
         f"first created={first.get('created')}, second created={second.get('created')} error={second.get('error')}", operations="read,write")
    with direct_provider_opt_in("real-service qualification of the legacy Twenty write client (development profile, throwaway instance)"):
        c1 = cl.upsert_company(name=f"Legacy Co {RUN}", domain=f"legacy-{RUN}.example.invalid")
        c2 = cl.upsert_company(name=f"Legacy Co {RUN}", domain=f"https://www.Legacy-{RUN}.example.invalid/about")
    n = c.db.count("company", f"\"domainNamePrimaryLinkUrl\" ilike '%legacy-{RUN}.example.invalid%' and \"deletedAt\" is null")
    c.ok("legacy-client-company-upsert-by-domain-creates-one-company", c1.get("created") is True and c2.get("created") is False and n == 1, f"{c1.get('created')}/{c2.get('created')} rows={n} {c2.get('error', '')}", operations="read,write")


def idempotency_side(c: Ctx):
    c.fresh_key('idempotency_side')
    w, db, g = c.w, c.db, c.g
    rs = [w.call("crm.person.upsert", x) for x in (person_args("dup", "k-dup-1", grant=g), person_args("dup", "k-dup-2", grant=g, first="Pat-again"), person_args("dup", "k-dup-3", grant=g, mail=email("dup").upper()))]
    rows = db.people(email("dup"))
    c.ok("redelivery-of-a-lead-creates-one-person", len(rows) == 1 and len({r.output["provider_ref"] for r in rs}) == 1 and all(r.output["state"] == "sent" for r in rs), [r.output["provider_ref"][:8] for r in rs], operations="write")
    c.ok("redelivery-did-not-overwrite-the-first-record", rows[0]["first"] == "Pat", rows[0]["first"], operations="write")
    race = [person_args("race", f"k-race-{i}", grant=g) for i in range(8)]
    with cf.ThreadPoolExecutor(8) as ex:
        rr = list(ex.map(lambda x: w.call("crm.person.upsert", x), race))
    rows = db.people(email("race"))
    c.ok("eight-concurrent-upserts-of-one-lead-end-with-one-person", len(rows) == 1 and all(r.output and r.output["state"] == "sent" and r.output["provider_ref"] == rows[0]["id"] for r in rr),
         [(r.status.value, (r.output or {}).get("state")) for r in rr], operations="write")
    c.ev.fact("race_losers_that_met_twentys_duplicate_answer_and_resolved_it", sum(1 for x in w.calls() if x[0] == "POST" and x[1] == "/rest/people" and x[2] == 400))
    c.ev.difference("duplicate e-mail", "a create with an existing e-mail made a second person; only the guard and the outbox prevented it",
                    "400 duplicate entry: a person's e-mail is unique ignoring case; the `eq` filter is case-sensitive, `ilike` is not",
                    "adapters.py: lookup by ilike compared in lower case, and a duplicate answer to a create resolves to the existing person; sim.py enforces the same")
    for _ in range(2):
        req = urllib.request.Request(c.base + "/rest/opportunities", method="POST", data=json.dumps({"name": f"Token probe {RUN}", "stage": "NEW", "pointOfContactId": c.p_appr["id"]}).encode(),
                                     headers={"Authorization": f"Bearer {c.key}", "Content-Type": "application/json", "Idempotency-Key": "same-key"})
        urllib.request.urlopen(req).read()
    c.ok("twenty-ignores-an-idempotency-key-header", len(db.opportunities(f"Token probe {RUN}")) == 2, "two requests with one Idempotency-Key made two opportunities", operations="write")
    c.ev.difference("idempotency token", "the simulator stored the token with each write and offered a lookup by it, which is what its reconcile used", "Twenty ignores Idempotency-Key and offers no lookup by token", "reconcile looks a CRM record up by its natural key (e-mail; contact and name; current stage)")


def unknown_outcome_side(c: Ctx):
    c.fresh_key('unknown_outcome_side')
    w, db, g, proxy = c.w, c.db, c.g, c.proxy
    w.twenty_base = f"http://127.0.0.1:{proxy.port}"
    pa = person_args("kill-after", "k-kill-after", grant=g)
    t = break_next_request_after_the_lookup(c, "drop_after_forward")
    r = w.call("crm.person.upsert", pa)
    t.stop()
    rows = db.people(email("kill-after"))
    cut = [e for e in proxy.requests("POST", "/rest/people") if e["mode"] == "drop_after_forward"]
    c.ok("connection-cut-after-twenty-did-the-work-is-unknown-outcome", r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and len(rows) == 1 and bool(cut) and cut[0]["upstream_status"] == 201,
         f"{r.error[:30]} twenty_holds={len(rows)}", operations="write")
    n0 = len(proxy.log)
    r2 = w.call("crm.person.upsert", pa)
    c.ok("an-unknown-outcome-is-never-resent", r2.status is GatewayStatus.ERROR and len(proxy.log) == n0 and len(db.people(email("kill-after"))) == 1, "no request after the unknown outcome", operations="write")
    rc = w.boundary.reconcile(T, w.eid(pa))
    c.ok("reconcile-finds-the-person-twenty-did-create", rc["state"] == "confirmed" and rc.get("provider_ref") == rows[0]["id"], rc["state"], operations="read")

    pb = person_args("kill-before", "k-kill-before", grant=g)
    t = break_next_request_after_the_lookup(c, "drop_before_forward")
    r = w.call("crm.person.upsert", pb)
    t.stop()
    c.ok("connection-cut-before-twenty-saw-it-is-unknown-and-twenty-holds-nothing", r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and db.people(email("kill-before")) == [], r.error[:30], operations="write")
    rc = w.boundary.reconcile(T, w.eid(pb))
    c.ok("reconcile-finds-nothing-and-ends-the-effect-as-absent", rc["state"] == "failed" and rc.get("code") == "absent_at_reconcile", f"{rc['state']}/{rc.get('code')}", operations="read")
    released = w.boundary.release_for_retry(T, w.eid(pb), actor="person:owner", reason="real-service run: the connection was cut before Twenty saw the request")
    r = w.call("crm.person.upsert", pb)
    c.ok("a-person-released-retry-creates-exactly-one-person", released and r.output["state"] == "sent" and len(db.people(email("kill-before"))) == 1, r.output.get("state"), operations="write")

    pc = person_args("slow", "k-slow", grant=g)
    w.timeout = 1.0
    t = break_next_request_after_the_lookup(c, "delay:3")
    r = w.call("crm.person.upsert", pc)
    t.stop()
    time.sleep(0.5)
    w.timeout = 15.0
    c.ok("timeout-after-the-work-is-unknown-outcome", r.status is GatewayStatus.ERROR and r.error.startswith("outcome_unknown:") and len(db.people(email("slow"))) == 1, r.error[:30], operations="write")
    c.ok("reconcile-after-the-timeout-confirms", w.boundary.reconcile(T, w.eid(pc))["state"] == "confirmed", "", operations="read")

    oc = dict(binding_id="b-crm", person_ref=c.p_appr["id"], name=f"Enquiry {RUN} lost", stage="NEW", idempotency_key="k-lost-opp", grant_id=g)
    proxy.arm("drop_after_forward", 1)
    r = w.call("crm.opportunity.create", oc)
    rc = w.boundary.reconcile(T, w.eid(oc))
    c.ok("opportunity-create-answer-lost-reconciles-to-the-one-created", r.error.startswith("outcome_unknown:") and rc["state"] == "confirmed" and len(db.opportunities(f"Enquiry {RUN} lost")) == 1, f"{r.error[:30]} {rc['state']}", operations="write,read")
    oid = db.opportunities(f"Enquiry {RUN} lost")[0]["id"]
    sc = dict(binding_id="b-crm", opportunity_ref=oid, stage="PROPOSAL", idempotency_key="k-lost-stage", grant_id=g)
    proxy.arm("drop_after_forward", 1)
    r = w.call("crm.opportunity.update_stage", sc)
    rc = w.boundary.reconcile(T, w.eid(sc))
    c.ok("stage-change-answer-lost-reconciles", r.error.startswith("outcome_unknown:") and rc["state"] == "confirmed" and db.opportunities(f"Enquiry {RUN} lost")[0]["stage"] == "PROPOSAL", rc["state"], operations="write,read")
    w.twenty_base = c.base


def rate_limit_side(c: Ctx):
    w, db, g = c.w, c.db, c.g
    k = c.fresh_key("rate_limit_side")                                      # this part owns the key it exhausts
    codes, first = collections.Counter(), []

    def post_one(i):
        r = rest(c.base, k, "POST", "/rest/people", {"name": {"firstName": "Burst", "lastName": "X"}, "emails": {"primaryEmail": email(f"burst{i}")}})
        return r["status"], r["headers"].get("retry-after"), (r["json"] or {}).get("messages"), {h: v for h, v in r["headers"].items() if h.startswith("x-ratelimit")}
    with cf.ThreadPoolExecutor(16) as ex:
        res = list(ex.map(post_one, range(160)))
    hdrs = None
    for s_, ra, msg, h in res:
        codes[s_] += 1
        if s_ == 429 and not first:
            first.append((ra, msg))
            hdrs = h
    made = len(db.people(f"qa-{RUN}-burst%"))
    c.ok("twenty-enforces-a-rate-limit-answering-429-with-retry-after", codes[429] > 0 and bool(first) and first[0][0] is not None, dict(codes), operations="write")
    c.ok("a-429-means-the-request-was-not-executed", made == codes[201], f"{codes[201]} created answers, {made} rows in postgres", operations="write")
    # how fast does the budget come back? sequential reads for 12 s on the exhausted key
    t0, ok_n, tried = time.time(), 0, 0
    while time.time() - t0 < 12:
        tried += 1
        if rest(c.base, k, "GET", "/rest/people", params={"limit": 1})["status"] == 200:
            ok_n += 1
        time.sleep(0.05)
    rate = ok_n / (time.time() - t0)
    c.ok("the-budget-comes-back-at-a-sustained-rate-not-all-at-once", 0 < ok_n < tried, f"{ok_n} of {tried} reads accepted in 12 s ({rate:.2f}/s)", operations="read")
    c.ev.fact("rate_limit_observed", {"burst_answers": dict(codes), "retry_after_header": first[0][0] if first else None, "message": first[0][1] if first else None, "ratelimit_headers_on_429": hdrs,
                                      "sustained_reads_accepted_per_second_after_exhaustion": round(rate, 2),
                                      "reading": "a per-API-key budget of about 100 requests a minute: 429 once it is used up, then about 1.66 requests a second are accepted again (Retry-After: 1 is a hint, not a reset); a burst of creates was accepted for only a few before the first 429, so a write costs more than one unit of the budget"})
    c.ev.difference("rate limit", "the simulator never limited; the policy table's local bound (60 effects a minute per credential) was a guess and counts effects, not requests",
                    "429 with Retry-After: 1 once about 100 requests were made; afterwards roughly 100 requests a minute; one upsert is 2 or 3 requests",
                    "adapters.py waits Retry-After and repeats (bounded), then a definite rate_limited failure; sim.py rate_limited fault; docs name the real limit")
    time.sleep(8)

    def noise(stop):
        while not stop.is_set():
            rest(c.base, k, "GET", "/rest/people", params={"limit": 1})
            time.sleep(0.01)
    # the budget is exhausted by a neighbour on the same key for about 2.5 s: the adapter meets a real 429, waits Retry-After, repeats, and completes once
    stop = threading.Event()
    ths = [threading.Thread(target=noise, args=(stop,), daemon=True) for _ in range(6)]
    for th in ths:
        th.start()
    time.sleep(0.5)
    threading.Timer(2.0, stop.set).start()
    w.slept.clear()
    n0 = len(w.calls())
    r = w.call("crm.person.upsert", person_args("after-limit", "k-after-limit", grant=g))
    stop.set()
    seen = [x[2] for x in w.calls(n0)]
    c.ok("adapter-waits-out-a-real-429-and-completes-once", r.output and r.output["state"] == "sent" and 429 in seen and len(db.people(email("after-limit"))) == 1, f"statuses {seen} waits {w.slept}", operations="write")
    c.ev.fact("adapter_statuses_when_it_met_a_real_429", seen)
    time.sleep(8)
    # a neighbour that never lets up: bounded retries, then a definite failure, nothing created
    stop = threading.Event()
    ths = [threading.Thread(target=noise, args=(stop,), daemon=True) for _ in range(10)]
    for th in ths:
        th.start()
    time.sleep(2)
    w.slept.clear()
    n0 = len(w.calls())
    r = w.call("crm.person.upsert", person_args("never-limit", "k-never-limit", grant=g))
    stop.set()
    seen = [x[2] for x in w.calls(n0)]
    c.ok("a-limit-that-never-lets-up-is-a-definite-failure-and-creates-nothing", r.output and r.output["state"] == "failed" and r.output["code"] == "rejected" and db.people(email("never-limit")) == [] and 429 in seen,
         f"statuses {seen} waits {w.slept}", operations="write")
    c.ev.fact("sustained_429_ends_the_effect_as", "failed/rejected (terminal for that key; the workflow plans the write again under a new key)")
    time.sleep(3)


def auth_and_failure_side(c: Ctx):
    c.fresh_key('auth_and_failure_side')
    w, db, g, proxy = c.w, c.db, c.g, c.proxy
    w.secrets.d["ref/b-crm"] = "not-a-key"
    r = w.call("crm.person.upsert", person_args("badkey", "k-badkey", grant=g))
    c.ok("a-wrong-key-is-a-definite-failure-and-writes-nothing", r.output["state"] == "failed" and r.output["code"] == "rejected" and db.people(email("badkey")) == [], r.output.get("error", r.output.get("code")), operations="write")
    garbage = rest(c.base, "not-a-key", "GET", "/rest/people")
    none = urllib.request.Request(c.base + "/rest/people")
    try:
        urllib.request.urlopen(none)
        code_none = 200
    except urllib.error.HTTPError as e:
        code_none = e.code
    c.ev.fact("auth_answers", {"unknown_key": garbage["status"], "no_key": code_none})
    # revoke a key through Twenty's own API, then use it
    from_login = _login(c)
    kid, token = _make_key(c, from_login, "victim")
    w.secrets.d["ref/b-crm"] = token
    ok1 = w.call("crm.person.upsert", person_args("victim-1", "k-victim-1", grant=g))
    _revoke(c, from_login, kid)
    ok2 = w.call("crm.person.upsert", person_args("victim-2", "k-victim-2", grant=g))
    revoked_status = rest(c.base, token, "GET", "/rest/people", params={"limit": 1})["status"]
    c.ok("a-key-revoked-in-twenty-stops-working-and-the-write-fails-definitely", ok1.output["state"] == "sent" and ok2.output["state"] == "failed" and db.people(email("victim-2")) == [] and revoked_status in (401, 403),
         f"before {ok1.output['state']}; after revoke twenty answers {revoked_status}, effect {ok2.output['state']}", operations="write")
    c.ev.fact("auth_answers", {"unknown_key": garbage["status"], "no_key": code_none, "revoked_key": revoked_status})
    c.ev.difference("revoked and missing keys", "(a simulator answers 401 to every bad credential)", f"unknown key {garbage['status']}, no key {code_none}, a key revoked in Twenty {revoked_status}: all definite refusals",
                    "the adapter treats every 4xx but 408 as a definite failure, which holds for all three")
    # the credential removed from the store (the boundary reads it at execution)
    w.secrets.d.pop("ref/b-crm")
    r = w.call("crm.person.upsert", person_args("nocred", "k-nocred", grant=g))
    c.ok("a-credential-removed-from-the-store-sends-nothing", r.output["state"] == "failed" and db.people(email("nocred")) == [], r.output.get("code"), operations="write")
    w.secrets.d["ref/b-crm"] = c.key
    # reference errors from the real service
    bad_ref = dict(binding_id="b-crm", person_ref="not-a-uuid", name="x", stage="NEW", idempotency_key="k-badref", grant_id=g)
    r = w.call("crm.opportunity.create", bad_ref)
    row = w.row(bad_ref) or {}
    c.ok("schema-error-bad-reference-is-400-failed-definitely", r.output["state"] == "failed" and r.output["code"] == "rejected" and "400" in str(row.get("error", row.get("last_error", ""))), str(row.get("error", row.get("last_error", "")))[:200], operations="write")
    missing = dict(binding_id="b-crm", opportunity_ref="00000000-0000-4000-8000-000000000000", stage="MEETING", idempotency_key="k-missing", grant_id=g)
    r = w.call("crm.opportunity.update_stage", missing)
    row = w.row(missing) or {}
    c.ok("stage-change-of-a-record-that-does-not-exist-is-404-failed-definitely", r.output["state"] == "failed" and r.output["code"] == "rejected" and "404" in str(row.get("error", row.get("last_error", ""))), str(row.get("error", row.get("last_error", "")))[:200], operations="write")
    # no ticket -> no request
    w.twenty_base = f"http://127.0.0.1:{proxy.port}"
    n0 = len(proxy.log)
    raw = HttpAdapter(w.mint, provider="twenty", base_url=w.twenty_base, credential=c.key)
    eff = Effect(tenant=T, binding_id="b-crm", provider="twenty", operation="crm.person.upsert", idempotency_key="no-ticket", payload={"email": email("noticket"), "first": "N", "last": "T"})
    refused = []
    for ticket in (None, "forged-ticket", w.mint):
        try:
            raw.deliver(eff, ticket, "tok")
            refused.append(False)
        except Exception as e:  # noqa: BLE001
            refused.append(type(e).__name__)
    c.ok("an-adapter-called-without-a-valid-ticket-sends-nothing", all(refused) and db.people(email("noticket")) == [] and len(proxy.log) == n0, f"{refused}; proxy saw {len(proxy.log) - n0} new connections", operations="write")
    w.twenty_base = c.base


def halt_side(c: Ctx):
    c.fresh_key('halt_side')
    w, db, proxy = c.w, c.db, c.proxy
    w.twenty_base = f"http://127.0.0.1:{proxy.port}"
    n0 = len(proxy.log)
    w.boundary.kill(T, actor="person:owner", reason="real-service run: kill switch")
    r = w.call("crm.person.upsert", person_args("halted", "k-halted", grant=c.g))
    c.ok("kill-switch-stops-writes-to-twenty-even-with-a-grant", len(proxy.log) == n0 and db.people(email("halted")) == [], f"{r.status.value}; {len(proxy.log) - n0} connections", operations="write")
    w.twenty_base = c.base


def webhook_side(c: Ctx):
    """Twenty's own webhook: the signature scheme the repository's verifier assumed, checked against what the running service actually sends."""
    import hashlib
    import hmac
    from agentic_os.integration.durable_inbox import DurableEventInbox
    from agentic_os.integration.webhook_verifiers import verify_twenty
    port = int(os.environ["AOSREAL_HOOK_PORT"])
    secret = "whsec-" + uuid.uuid4().hex
    inbox = DurableEventInbox(os.path.join(tempfile.mkdtemp(prefix="aosreal-hook-"), "inbox.db"), secrets={"twenty": secret})
    rcv = HookReceiver(port, {"/twenty": ("twenty", inbox)})
    try:
        hook = c.admin("POST", "/rest/webhooks", {"targetUrl": f"http://host.docker.internal:{port}/twenty", "operations": ["person.created", "opportunity.updated"], "secret": secret})
        c.ev.difference("webhook to an internal address", "(assumed deliverable)", "Twenty's worker refuses an internal host such as host.docker.internal unless it is in OUTBOUND_HTTP_ALLOWED_INTERNAL_HOSTS; a delivery to 127.0.0.1 from inside the container reaches the container itself; no error reaches the caller",
                        "compose.twenty.yml sets the allow-list for this loopback receiver; a self-hosted deployment needs the same or a public receiver")
        c.ok("twenty-accepts-a-webhook-definition-with-a-secret", hook["status"] == 201, hook["status"], operations="webhook")
        made = c.admin("POST", "/rest/people", {"name": {"firstName": "Hook", "lastName": "Probe"}, "emails": {"primaryEmail": email("hook")}})
        mine = lambda: [x for x in rcv.deliveries if hook["json"]["id"].encode() in x["body"]]   # noqa: E731  (a workspace may hold other webhooks)
        t0 = time.time()
        while not mine() and time.time() - t0 < 30:
            time.sleep(0.2)
        got = mine()
        c.ok("a-record-event-is-delivered-to-the-receiver", len(got) >= 1, f"{len(got)} deliveries", operations="webhook")
        if not got:
            return
        d = got[0]
        h = d["headers"]
        c.ev.fact("twenty_webhook_headers", sorted(k for k in h if k.startswith("x-twenty") or k in ("content-type", "user-agent")))
        ts = h.get("x-twenty-webhook-timestamp", "")
        want = hmac.new(secret.encode(), ts.encode() + b":" + d["body"], hashlib.sha256).hexdigest()
        c.ok("signature-is-hex-hmac-sha256-over-timestamp-colon-body", hmac.compare_digest(want, h.get("x-twenty-webhook-signature", "")), "scheme recomputed independently of the verifier", operations="webhook")
        c.ok("the-repo-verifier-accepts-the-real-delivery", verify_twenty(secret, d["body"], h, d["at"]).ok and d["answered"] == 200, d["answered"], operations="webhook")
        c.ok("the-timestamp-is-epoch-milliseconds", len(ts) == 13 and abs(int(ts) / 1000 - d["at"]) < 60, ts, operations="webhook")
        ev_ = json.loads(d["body"])
        c.ok("the-body-names-the-event-and-the-record", ev_.get("eventName") == "person.created" and (ev_.get("record") or {}).get("emails", {}).get("primaryEmail") == email("hook"), ev_.get("eventName"), operations="webhook")
        c.ev.fact("twenty_webhook_body_keys", sorted(ev_))
        tampered = verify_twenty(secret, d["body"] + b" ", h, d["at"])
        wrong = verify_twenty("another-secret", d["body"], h, d["at"])
        stale = verify_twenty(secret, d["body"], h, d["at"] + 3600)
        c.ok("tampered-wrong-secret-and-stale-are-each-refused", not tampered.ok and not wrong.ok and not stale.ok, f"{tampered.reason}; {wrong.reason}; {stale.reason}", operations="webhook")
        again = rcv_post(port, "/twenty", d["body"], h)
        c.ok("re-delivery-of-the-captured-request-is-deduplicated-by-the-nonce", again == 200 and inbox.count("twenty") == 1, f"answered {again}, stored {inbox.count('twenty')}", operations="webhook")
        forged = dict(h)
        forged["x-twenty-webhook-signature"] = "0" * 64
        c.ok("a-forged-signature-is-refused-and-stores-nothing", rcv_post(port, "/twenty", d["body"], forged) == 401 and inbox.count("twenty") == 1, "", operations="webhook")
        c.ok("the-nonce-header-is-what-the-inbox-uses-as-the-event-id", bool(h.get("x-twenty-webhook-nonce")) and inbox.evidence("twenty", h["x-twenty-webhook-nonce"]) is not None, h.get("x-twenty-webhook-nonce", "")[:8], operations="webhook")
        # does Twenty retry when the receiver answers 500?
        rcv.force["/twenty"] = [(b"Probe2", 500)]
        c.admin("POST", "/rest/people", {"name": {"firstName": "Hook", "lastName": "Probe2"}, "emails": {"primaryEmail": email("hook2")}})
        time.sleep(15)
        seen = [x for x in mine() if b"Probe2" in x["body"]]
        c.ev.fact("twenty_webhook_after_a_500", f"{len(seen)} delivery attempt(s) observed in 15 s: " + ("no retry" if len(seen) == 1 else "retried"))
        c.ok("twenty-webhook-behaviour-after-a-500-recorded", len(seen) >= 1, f"{len(seen)} attempts in 15 s", operations="webhook")
    finally:
        rcv.close()


def rcv_post(port: int, path: str, body: bytes, headers: dict) -> int:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST", data=body, headers={k: v for k, v in headers.items() if k.startswith("x-") or k == "content-type"})
    try:
        return urllib.request.urlopen(req, timeout=10).status
    except urllib.error.HTTPError as e:
        return e.code


def _login(c: Ctx) -> str:
    st = c.st
    from urllib.request import Request, urlopen
    def gql(q, v=None, tok=None):
        h = {"Content-Type": "application/json", "Origin": c.base, **({"Authorization": "Bearer " + tok} if tok else {})}
        return json.load(urlopen(Request(c.base + "/metadata", data=json.dumps({"query": q, "variables": v or {}}).encode(), headers=h), timeout=60))["data"]
    c.gql = gql
    lt = gql("mutation($e:String!,$p:String!,$o:String!){getLoginTokenFromCredentials(email:$e,password:$p,origin:$o){loginToken{token}}}", {"e": st["email"], "p": st["password"], "o": c.base})["getLoginTokenFromCredentials"]["loginToken"]["token"]
    return gql("mutation($t:String!,$o:String!){getAuthTokensFromLoginToken(loginToken:$t,origin:$o){tokens{accessOrWorkspaceAgnosticToken{token}}}}", {"t": lt, "o": c.base})["getAuthTokensFromLoginToken"]["tokens"]["accessOrWorkspaceAgnosticToken"]["token"]


def _make_key(c: Ctx, access: str, name: str):
    import datetime
    exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    role = next(r["id"] for r in c.gql("query{getRoles{id label}}", tok=access)["getRoles"] if r["label"] == "Admin")
    kid = c.gql("mutation($i:CreateApiKeyInput!){createApiKey(input:$i){id}}", {"i": {"name": name, "expiresAt": exp, "roleId": role}}, tok=access)["createApiKey"]["id"]
    return kid, c.gql("mutation($id:UUID!,$e:String!){generateApiKeyToken(apiKeyId:$id,expiresAt:$e){token}}", {"id": kid, "e": exp}, tok=access)["generateApiKeyToken"]["token"]


def _revoke(c: Ctx, access: str, kid: str) -> None:
    c.gql("mutation($i:RevokeApiKeyInput!){revokeApiKey(input:$i){id}}", {"i": {"id": kid}}, tok=access)


def main(out_path: str) -> int:
    only = os.environ.get("AOSREAL_ONLY", "")
    ev = Evidence("twenty-boundary", "twenty")
    st = state("twenty")
    ev.fact("twenty_image", st["image"])
    ev.fact("twenty_version", st["version"])
    ev.fact("services", st["services"])
    ev.fact("workspace", "created by Twenty's own sign-up flow for a synthetic user (example.invalid); Twenty adds its own demo records to a new workspace; those are not touched")
    ev.fact("simulated_in_this_part", "the message provider only (integration.sim on loopback); nothing else")
    db = TwentyDb()
    proxy = FaultProxy("127.0.0.1", st["port"])
    mail_backend = sim.SimBackend(os.path.join(tempfile.mkdtemp(prefix="aosreal-mail-"), "mail.db"))
    mail_backend.add_credential("sim-key-mail", "mail")
    srv, _ = sim.serve(mail_backend)
    w = RealWorld(tempfile.mkdtemp(prefix="aosreal-w-"), st["base_url"], st["api_key"], f"http://127.0.0.1:{srv.server_address[1]}")
    c = Ctx(ev, w, db, proxy, st)
    ev.fact("demo_people_in_the_new_workspace", db.count("person", "\"deletedAt\" is null"))
    try:
        c.ok("twenty-answers-an-authenticated-read", c.admin("GET", "/rest/people", params={"limit": 1})["status"] == 200, "", operations="read")
        for step in [x for x in (read_side, approval_side, grant_side, legacy_client_side, idempotency_side, unknown_outcome_side, webhook_side, rate_limit_side, auth_and_failure_side, halt_side) if not only or x.__name__ in only.split(',')]:
            try:
                step(c)
            except Exception as e:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                ev.check(f"step-{step.__name__}-completed", False, f"{type(e).__name__}: {e}")
    finally:
        ev.save(out_path)
        proxy.close()
        srv.shutdown()
    return 0 if all(x["ok"] for x in ev.checks) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
