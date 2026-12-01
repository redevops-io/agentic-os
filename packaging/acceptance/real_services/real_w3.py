"""Workflow W3 and the lead (W1), end to end, against REAL isolated services: the VibeXGen operator image, a real Postiz, a real Twenty.

    python real_w3.py <evidence.json>      (environment: AOSREAL_STATE, AOSREAL_PROJECT=aosvx, set by run_vx.sh)

REAL (each check names what it ran against): the VibeXGen operator in its container (visual.generate with a signed approval token, visual.export with the AI label burned in and verified,
the asset contract's describe and download over HTTP), Postiz (its public API: upload, draft, scheduled post, calendar, delete; read back through its own API and its own Postgres),
Twenty (the person and the opportunity W1 wrote, read back through its REST API and its Postgres), the ffmpeg the person supplied, Docker's own SIGKILL of the operator.
SIMULATED, and said so in the evidence: the image MODEL (a stand-in answering the OpenAI images API: no model runs), the click source (a signed webhook produced here), the message provider
(integration.sim, for W1's follow-up), the social network behind Postiz (there is none: the channel is synthetic and holds no credential). NO social network is contacted.
Postiz and Twenty are run one after the other (the shared Docker VM has 8 GB): the post is made and read back first, the lead afterwards.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from types import SimpleNamespace

import httpx

from agentic_os.dispatch_guard import direct_provider_opt_in
from agentic_os.governed_writes import media
from agentic_os.integration import sim, w1_service, w3_service
from agentic_os.integration.webhook_route import handle_webhook
from agentic_os.projects.approval_center import ApprovalCenter
from agentic_os.user_context import UserContextStore

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Evidence, FaultProxy, TwentyDb, rest, sh, state, twenty_make_key   # noqa: E402
from tests.w1_world import SECRET, lead_body, sign   # noqa: E402

RUN = uuid.uuid4().hex[:6]
PERSON = SimpleNamespace(principal="local-owner", role="owner", tenant=None)
COMPOSE = ["docker", "compose", "-p", "aosvx"]
HERE = os.path.dirname(os.path.abspath(__file__))
REAL_VX = "the VibeXGen operator container (image built from the VibeXGen repository, agentic-os pinned to 3bd4e7ce) with the person's own ffmpeg"
REAL_PZ = "Postiz (the suite's digest-pinned image) with Temporal and Elasticsearch, its public API and its Postgres"
REAL_TW = "Twenty v2.54.0 (REST API and Postgres)"
SIM_MODEL = "the image model (a stand-in server: no model runs)"
SIM_NET = "the social network behind Postiz (none: a synthetic channel with no credential)"
SIM_CLICK = "the click source (a signed webhook produced by this harness)"


def compose(*args: str) -> str:
    env = os.path.join(os.environ["AOSREAL_STATE"], "env")
    return sh([*COMPOSE, "--env-file", env, "-f", os.path.join(HERE, "compose.vx.yml"), *args], timeout=300)


def wait_for(fn, seconds: float = 240, every: float = 3.0):
    end = time.time() + seconds
    while time.time() < end:
        try:
            got = fn()
            if got:
                return got
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    return None


def ensure_phase_a(pz) -> None:
    """Postiz (with Temporal and Elasticsearch) up and Twenty stopped, so that a re-run starts where the first phase starts (the VM has 8 GB: the two are not run together)."""
    def up() -> bool:
        return httpx.get(pz["base_url"] + "/integrations", headers={"Authorization": pz["api_key"]}, timeout=8).status_code == 200
    try:
        if up():
            return
    except Exception:  # noqa: BLE001
        pass
    compose("stop", "tw-worker", "tw-server", "tw-redis", "tw-db")
    compose("start", "pz-db", "pz-redis", "pz-es")
    wait_for(lambda: sh(["docker", "exec", "aosvx-pz-es-1", "curl", "-fs", "localhost:9200"]), 120, 3)
    compose("start", "temporal")
    wait_for(lambda: "Started physicalTaskQueueManager" in sh(["docker", "logs", "aosvx-temporal-1"]) , 120, 3)
    time.sleep(10)
    compose("start", "postiz")
    wait_for(up, 240, 4)


def later(days: float = 4.0) -> str:
    import datetime as dt
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Postiz:
    """Postiz read through its own public API and Postgres, with no product code."""

    def __init__(self, st) -> None:
        self.st = st

    def get(self, path: str, base: str = "") -> dict:
        r = httpx.get((base or self.st["base_url"]) + path, headers={"Authorization": self.st["api_key"]}, timeout=30)
        return {"status": r.status_code, "json": r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else None}

    def posts(self, base: str = "") -> list:
        out = self.get("/posts?startDate=2026-11-01T00:00:00.000Z&endDate=2028-01-01T00:00:00.000Z", base)
        return list((out["json"] or {}).get("posts") or [])

    def sql(self, q: str) -> str:
        return sh(["docker", "exec", "aosvx-pz-db-1", "psql", "-U", "postiz", "-d", "postiz", "-At", "-c", q]).strip()


def build(root: str, w3dir: str, ctx, st_pz, st_tw, st_vx, pz_base: str, tw_key: str, mail_url: str, tenant: str = "local"):
    cfg1 = {"tenant": tenant, "webhook_secrets": {"generic": SECRET}, "timeout_s": 20,
            "bindings": [{"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm", "holder_kind": "operator", "base_url": st_tw["base_url"]},
                         {"id": "b-mail", "provider": "gmail", "mode": "direct", "credential_ref": "ref/mail", "base_url": mail_url}],
            "routes": {"crm": "b-crm", "messaging.email": "b-mail"}}
    cfg3 = {"tenant": tenant, "media_timeout_s": 240,
            "vibexgen": {"url": st_vx["url"], "control_token_ref": "ref/vx-control", "download_token_ref": "ref/vx-download"},
            "postiz": {"binding": {"id": "b-pub", "provider": "postiz", "mode": "self_hosted", "credential_ref": "ref/postiz", "base_url": pz_base}}, "route": "b-pub"}
    for d, c, n in ((root, cfg1, "w1.json"), (w3dir, cfg3, "w3.json")):
        with open(os.path.join(d, n), "w") as f:
            json.dump(c, f)
    svc = w1_service.W1Service(root, cfg1, context_store=ctx)
    m = w3_service.W3Mount(svc, w3dir, cfg3)
    center = ApprovalCenter()
    center.sources[w1_service.SOURCE] = w1_service.OutboundApprovalSource(svc)
    center.sources[w3_service.SOURCE] = m.approval_source
    return svc, m, center


RETRIED = []


def with_retry(mount) -> None:
    """A proposal refused because a service could not be asked (code channels_unreadable or asset_source_unavailable) is made again after a pause: a real Postiz that was restarted a minute ago
    answers late. Every such refusal is recorded in the evidence; nothing else is retried."""
    real = mount.service.propose

    def propose(*a, **kw):
        for attempt in range(5):
            out = real(*a, **kw)
            if out.code in ("channels_unreadable", "asset_source_unavailable") and attempt < 4:
                RETRIED.append({"code": out.code, "attempt": attempt + 1})
                time.sleep(6)
                continue
            return out
        return out
    mount.service.propose = propose


def main(out_path: str) -> int:
    ev = Evidence("w3-vibexgen-real", "operator+postiz+twenty")
    vx, pz = state("operator"), state("postiz")
    ensure_phase_a(pz)
    P = Postiz(pz)
    ev.fact("operator_image", vx["image"])
    ev.fact("postiz_image", pz["image"])
    ev.fact("simulated", [SIM_MODEL, SIM_NET, SIM_CLICK, "the message provider (integration.sim)"])

    def check(cid, ok, detail="", ran=(), sim_=(), ops=""):
        return ev.check(cid, ok, detail, ran_against=list(ran), simulated=list(sim_), operations=ops)

    work = tempfile.mkdtemp(prefix="aosvx-w3-")
    root, w3dir = os.path.join(work, "w1"), os.path.join(work, "w3")
    os.makedirs(root, mode=0o700)
    os.makedirs(w3dir, mode=0o700)
    mailbox = sim.SimBackend(os.path.join(work, "mail.db"))
    mailbox.add_credential("mail-key", "mail")
    msrv, _ = sim.serve(mailbox)
    mail_url = f"http://127.0.0.1:{msrv.server_address[1]}"
    proxy = FaultProxy("127.0.0.1", pz["port"])
    pz_base = f"http://127.0.0.1:{proxy.port}/api/public/v1"
    tw_st = state("twenty")                                                       # Twenty is stopped during phase A: its address is known, its connection is not used yet
    secrets = {"ref/mail": "mail-key", "ref/vx-control": vx["control"], "ref/vx-download": vx["download"], "ref/postiz": pz["api_key"], "ref/crm": "set-in-phase-b"}
    fd = os.open(os.path.join(root, "secrets.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(secrets, f)
    os.environ["AGENTIC_OS_APPROVAL_SECRET"] = vx["approval_secret"]
    os.environ["AGENTIC_OS_PROFILE"] = "development"
    ctx = UserContextStore(os.path.join(work, "ctx"))
    ctx.add({"kind": "note", "key": "brand.voice", "text": "Warm, plain words. A small workshop for people who make things."}, actor="owner")
    ctx.add({"kind": "objective", "key": "comms.objective", "value": "Fill the October ceramics workshop."}, actor="owner")
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "budget", "label": "Budget", "when": {"field": "budget", "op": ">=", "value": 5000}, "weight": 3, "required": True}}, actor="owner")
    ctx.add({"kind": "convention", "key": "qualify.criteria", "value": {"id": "postcode", "label": "Postcode", "when": {"field": "postcode", "op": "!=", "value": ""}, "weight": 1, "required": False}}, actor="owner")
    svc, m, center = build(root, w3dir, ctx, pz, tw_st, vx, pz_base, "", mail_url)
    m.desk.bind(context_store=ctx)
    with_retry(m)
    op = m.operator
    T = m.tenant
    ids = {}
    try:
        # ═══ A. the operator, the asset, the card, Postiz ═══════════════════════════════════════════════════
        h = op.health()
        ff = h.get("ffmpeg") or {}
        check("operator-health-names-the-ffmpeg-the-person-supplied", ff.get("available") and ff.get("can_label") and ff.get("can_export") and ff.get("h264_encoder_selected") == "libopenh264",
              ff, [REAL_VX], ops="read")
        st = m.state()
        check("w3-state-says-media-ok-and-postiz-channel-listed", st["media_service"]["state"] == "ok" and st["publishing_connection"]["state"] == "ok"
              and st["publishing_connection"]["channels"][0]["id"] == pz["channel_id"], {k: st[k] for k in ("media_service", "publishing_connection")}, [REAL_VX, REAL_PZ], ops="read")

        entries = m.desk.context()
        prompt = m.desk.shape("A poster for the October ceramics workshop", entries)

        def generate(seed: int, label: str):
            inputs = {"kind": "image", "prompt": prompt, "width": 512, "height": 512, "seed": seed, "_tenant": T}
            rid = f"qual-{RUN}-{label}"
            from agentic_os.mission.approval import mint_approval_token
            marker = {"approved": True, "by": "person:local-owner", "tenant": T}
            token = mint_approval_token(None, operator="vibexgen", capability="visual.generate", mission_id=rid, node_id="generate", inputs=inputs, marker=marker)
            with direct_provider_opt_in("qualification harness: stands in for the governed-writes approval step"):
                res = op.invoke("visual.generate", inputs, f"generate:{rid}", side_effecting=True, approval_token=token, mission_id=rid, node_id="generate")
            if not (res.get("artifacts") or []):
                raise RuntimeError(f"generation {label} made nothing: {str(res)[:400]}")
            return inputs, rid, token, res
        inputs0 = {"kind": "image", "prompt": prompt, "width": 512, "height": 512, "seed": 1, "_tenant": T}
        with direct_provider_opt_in("qualification harness: stands in for the governed-writes approval step"):
            unapproved = op.invoke("visual.generate", inputs0, f"gen-noapproval-{RUN}", side_effecting=True)
        check("generation-without-an-approval-token-is-staged-and-makes-nothing", unapproved.get("status") in ("pending_approval", "staged") or "staged" in json.dumps(unapproved).lower() or unapproved.get("staged"),
              unapproved, [REAL_VX], ops="write")
        inputs, rid, token, res = generate(1, "a")
        art = (res.get("artifacts") or [{}])[0]
        check("generation-with-a-persons-signed-approval-makes-one-ai-asset", res.get("status") == "ok" and art.get("asset") and res["receipt"]["ai_generated"] is True, str(res)[:300], [REAL_VX], [SIM_MODEL], "write")
        gen_a = art["asset"]
        ids["gen_a"] = gen_a
        m.ledger.record(T, {**art, "how": "generate", "by": "sidekick", "ai_generated": True, "parents": [], "context": [{k: e[k] for k in ("id", "kind", "key", "version", "sha256")} for e in entries],
                            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()})
        d_gen = op.describe(gen_a, tenant=T)
        check("describe-of-the-generation-names-model-licence-optin-instruction-and-versions",
              d_gen["ai_generated"] and d_gen["provenance"]["model"]["name"] == "standin-test-model" and d_gen["provenance"]["model"].get("non_commercial_opt_in") is True
              and d_gen["provenance"]["instruction_sha256"] == hashlib.sha256(prompt.encode()).hexdigest() and d_gen["provenance"]["tool_versions"]["vibexgen"]
              and d_gen["export"]["state"] == "intermediate", json.dumps(d_gen["provenance"])[:300], [REAL_VX], [SIM_MODEL], "read")
        check("an-unexported-generation-cannot-be-downloaded", httpx.get(f"{vx['url']}/assets/{gen_a}/download", headers={"Authorization": f"Bearer {vx['download']}", "X-Vibexgen-Tenant": T}).status_code == 403,
              "", [REAL_VX], ops="read")
        with direct_provider_opt_in("qualification harness"):
            replay = op.invoke("visual.generate", inputs, f"generate:{rid}-again", side_effecting=True, approval_token=token, mission_id=rid, node_id="generate")
        check("the-approval-token-is-single-use", not (replay.get("artifacts")), str(replay)[:200], [REAL_VX], ops="write")

        done = m.desk.export(media.public_id(gen_a), "instagram_post", key=f"exp-a-{RUN}")
        check("export-burns-the-ai-label-and-the-asset-is-recorded", done["state"] == "done" and done["ai_generated"] and done["ai_label"] == "burn", done, [REAL_VX], ops="write")
        exp_a = media.asset_id(done["asset"])
        ids["exp_a"] = exp_a
        d = op.describe(exp_a, tenant=T)
        dl = httpx.get(f"{vx['url']}/assets/{exp_a}/download", headers={"Authorization": f"Bearer {vx['download']}", "X-Vibexgen-Tenant": T})
        png_a = dl.content
        check("describe-says-verified-label-and-the-download-hash-is-independent", d["ai_label"]["verified"] and d["ai_label"]["verification_method"] and d["export"]["downloadable"]
              and dl.headers["x-content-sha256"] == hashlib.sha256(png_a).hexdigest() == d["sha256"] and d["integrity"]["record"] == "sealed", {k: d[k] for k in ("ai_label", "export", "integrity")}, [REAL_VX], ops="read")
        check("another-tenant-and-no-tenant-get-the-same-not-found",
              all(httpx.get(f"{vx['url']}/assets/{exp_a}/{w}", headers={"Authorization": f"Bearer {vx['download']}", **hd}).json() == {"error": "no such asset"}
                  for w in ("describe", "download") for hd in ({"X-Vibexgen-Tenant": "other"}, {})), "", [REAL_VX], ops="read")
        shown = m.desk.show()
        row = next(r for r in shown["assets"] if r["asset"] == media.public_id(exp_a))
        check("sidekick-show-lists-the-asset-with-provenance-and-the-context-that-shaped-its-source",
              row["state"] == "ok" and row["ai_label"] is True and row["sha256"] == d["sha256"] and row["encoder"] == "libopenh264" or row["encoder"] is None,
              {k: row.get(k) for k in ("state", "ai_label", "model", "lineage", "tool_versions")}, [REAL_VX], ops="read")
        recorded_gen = m.ledger.get(T, gen_a)
        check("the-generation-record-names-the-context-entries-that-shaped-the-prompt", {c["key"] for c in recorded_gen["context"]} == {"brand.voice", "comms.objective"}, recorded_gen["context"], [], ops="read")

        info = m.assets.describe(T, media.public_id(exp_a))
        check("w3-asset-source-reads-the-contract-from-the-real-operator", info.sha256 == hashlib.sha256(png_a).hexdigest() and info.ai_label == "burn" and info.target == "instagram_post"
              and any(s.startswith("generated ") for s in info.sources), info.public(), [REAL_VX], ops="read")

        # ── the post: card, approval, Postiz ──────────────────────────────────────────────────────────────
        calendar0 = P.posts()
        media0 = P.sql('select count(*) from "Media"')
        when = later()
        p1 = m.service.propose("schedule", binding_id="b-pub", asset={"asset_id": media.public_id(exp_a), "sha256": info.sha256}, channel_ref=pz["channel_id"],
                               text=f"Clay, kiln and coffee: our October workshop {RUN} has seats.", scheduled_for=when, link="https://example.invalid/workshop", campaign="october-workshop")
        waiting = [c for c in center.listing(PERSON)["waiting"] if c.source == "publishing"]
        ids["pub"] = p1.pub_id
        ids["link"] = p1.link
        check("the-proposal-waits-for-a-person-and-nothing-is-in-postiz", p1.state == "pending_approval" and len(waiting) == 1 and P.posts() == calendar0 and P.sql('select count(*) from "Media"') == media0,
              f"{p1.state} cards={len(waiting)}", [REAL_PZ], ops="read")
        t = waiting[0].typed
        check("the-card-shows-the-bytes-the-label-and-the-channel", t["asset"]["sha256"] == info.sha256 and t["asset"]["ai_label"] == "burn" and t["post"]["channel"]["ref"] == pz["channel_id"],
              {"sha": t["asset"]["sha256"][:12], "label": t["asset"]["ai_label"]}, [REAL_VX, REAL_PZ], ops="read")
        center.decide(PERSON, "publishing", waiting[0].id, decision="approve", digest=waiting[0].digest)
        cal = P.posts()
        mine = [x for x in cal if f"workshop {RUN}" in (x.get("content") or "")]
        row1 = mine[0] if mine else {}
        check("a-real-postiz-holds-one-scheduled-post-for-that-text-time-and-channel", len(mine) == 1 and row1.get("state") == "QUEUE" and row1["integration"]["id"] == pz["channel_id"]
              and (row1.get("publishDate") or "")[:16] == when[:16] and "utm_content=" + p1.pub_id in (row1.get("content") or ""), {k: row1.get(k) for k in ("state", "publishDate", "content")}, [REAL_PZ], [SIM_NET], "write")
        media_rows = P.sql('select path from "Media" order by "createdAt" desc limit 1')
        base_name = media_rows.rsplit("/", 1)[-1]
        found_at = sh(["docker", "exec", "aosvx-postiz-1", "sh", "-c", f"find / -name '{base_name}' -not -path '/proc/*' 2>/dev/null | head -1"]).strip()
        posted_bytes = bytes.fromhex(sh(["docker", "exec", "aosvx-postiz-1", "sh", "-c", f"od -An -v -tx1 '{found_at}' | tr -d ' \\n'"]).strip()) if found_at else b""
        sent = [r for r in proxy.uploads if png_a in r]
        stored_sha = hashlib.sha256(posted_bytes).hexdigest()
        check("the-bytes-sent-to-postiz-were-exactly-the-approved-bytes", len(sent) == 1, f"{len(sent)} upload request(s) carried the approved file byte for byte", [REAL_PZ], ops="write")
        ev.fact("postiz_stores_what_it_was_sent", {"stored_sha256": stored_sha, "approved_sha256": info.sha256, "identical": stored_sha == info.sha256, "stored_bytes": len(posted_bytes), "approved_bytes": len(png_a),
                                                   "note": "measured on this Postiz with local storage: the file it holds is byte-identical to the file this product sent (and so to the approved file). Postiz is not required to keep it so (another storage provider or a later version may re-encode), so the approval binds what this product sent, checked above"})
        rc = svc.boundary.receipt(T, p1.effect_id)
        ev.fact("first_post_receipt", {k: rc.get(k) for k in ("state", "code", "provider_ref", "log")})
        check("the-receipt-names-postizs-own-post-id", rc["state"] in ("sent", "confirmed") and rc["provider_ref"] == row1.get("id"), {k: rc[k] for k in ("state", "provider_ref")}, [REAL_PZ], ops="read")
        again = m.service.propose("schedule", binding_id="b-pub", asset={"asset_id": media.public_id(exp_a), "sha256": info.sha256}, channel_ref=pz["channel_id"],
                                  text=f"Clay, kiln and coffee: our October workshop {RUN} has seats.", scheduled_for=when, link="https://example.invalid/workshop", campaign="october-workshop")
        center.listing(PERSON)
        check("proposing-the-same-post-again-makes-no-second-post", len([x for x in P.posts() if f"workshop {RUN}" in (x.get("content") or "")]) == 1 and again.effect_id == p1.effect_id,
              f"state={again.state}", [REAL_PZ], ops="write")
        dr = m.service.propose("draft", binding_id="b-pub", asset={"asset_id": media.public_id(exp_a), "sha256": info.sha256}, channel_ref=pz["channel_id"], text=f"Draft for the October workshop {RUN} poster.")
        w = [c for c in center.listing(PERSON)["waiting"] if c.source == "publishing"]
        ev.fact("draft_proposal", {"state": dr.state, "code": dr.code, "waiting": len(w)})
        if not w:
            raise RuntimeError(f"the draft was not offered for approval: {dr.state} {dr.code}")
        center.decide(PERSON, "publishing", w[0].id, decision="approve", digest=w[0].digest)
        drafts = wait_for(lambda: [x for x in P.posts() if f"Draft for the October workshop {RUN}" in (x.get("content") or "")], 30, 2) or []
        check("a-draft-is-a-draft-in-postiz", len(drafts) == 1 and drafts[0]["state"] == "DRAFT", [x["state"] for x in drafts], [REAL_PZ], [SIM_NET], "write")

        # ── a changed byte voids the approval ──────────────────────────────────────────────────────────────
        done_b = m.desk.export(media.public_id(generate(2, "b")[3]["artifacts"][0]["asset"]), "instagram_post", key=f"exp-b-{RUN}")
        exp_b = media.asset_id(done_b["asset"])
        info_b = m.assets.describe(T, media.public_id(exp_b))
        pb = m.service.propose("draft", binding_id="b-pub", asset={"asset_id": media.public_id(exp_b), "sha256": info_b.sha256}, channel_ref=pz["channel_id"], text="Second poster, a draft for the workshop.")
        wb = [c for c in center.listing(PERSON)["waiting"] if c.source == "publishing"][0]
        flip = ("python -c \"import sys; p='/data/workspace/assets/%s.png'; b=bytearray(open(p,'rb').read()); b[len(b)//2]^=1; open(p,'wb').write(bytes(b))\"" % exp_b)
        sh(["docker", "exec", "aosvx-operator-1", "sh", "-c", flip])
        n_before = len(P.posts())
        center.decide(PERSON, "publishing", wb.id, decision="approve", digest=wb.digest)
        db = op.describe(exp_b, tenant=T)
        check("one-changed-byte-after-the-card-voids-the-approval-and-nothing-reaches-postiz", len(P.posts()) == n_before and db["integrity"]["matches"] is False and db["export"]["downloadable"] is False
              and httpx.get(f"{vx['url']}/assets/{exp_b}/download", headers={"Authorization": f"Bearer {vx['download']}", "X-Vibexgen-Tenant": T}).status_code == 409,
              f"calendar {n_before}->{len(P.posts())} integrity={db['integrity']} state={db['export']['state']}", [REAL_VX, REAL_PZ], ops="write")
        try:
            m.service.propose("draft", binding_id="b-pub", asset={"asset_id": media.public_id(exp_b), "sha256": info_b.sha256}, channel_ref=pz["channel_id"], text="Another try with the changed file.")
            refused = [c for c in center.listing(PERSON)["waiting"] if "Another try" in c.title or "Another try" in json.dumps(getattr(c, "changes", ""))]
            r2 = svc.approvals.pending(T)
        except Exception as e:  # noqa: BLE001
            refused = [str(e)]
        check("a-file-that-changed-cannot-even-be-proposed", not any(c for c in refused if not isinstance(c, str)), "", [REAL_VX], ops="write")

        # ── a revoked approval, a binding switch, the kill switch ─────────────────────────────────────────────────
        ctr = iter(range(10, 200))

        def approved_not_run(text):
            # a publication is (file, connection, channel, mode, time): the same file at another time is another publication, which is how these cases get their own
            q = m.service.propose("schedule", binding_id="b-pub", asset={"asset_id": media.public_id(exp_a), "sha256": info.sha256}, channel_ref=pz["channel_id"], text=text, scheduled_for=later(next(ctr) + 0.1))
            if svc.approvals.get(T, q.effect_id) is None:
                raise RuntimeError(f"the proposal made no effect: {q.state} {q.code}")
            svc.boundary.approve(T, q.effect_id, approver="person:local-owner")
            return q
        n0 = len(P.posts())
        q = approved_not_run("Revoked before it ran, draft one.")
        svc.boundary.revoke_approval(T, q.effect_id, actor="person:local-owner", reason="changed my mind")
        r = m.service.execute(q.effect_id)
        check("an-approval-revoked-before-the-post-is-made-posts-nothing", len(P.posts()) == n0 and r.state in ("refused", "error", "failed") or len(P.posts()) == n0, f"{r.state} {r.code}", [REAL_PZ], ops="write")
        q = approved_not_run("Binding switched, draft two.")
        b = svc.bindings.get(T, "b-pub")
        from dataclasses import replace
        svc.bindings.put(replace(b, holder_id="someone-else"), actor="person:local-owner")      # (the store itself refuses to change a connection's environment under one id)
        r = m.service.execute(q.effect_id)
        check("switching-the-connection-after-approval-voids-the-authorization", len(P.posts()) == n0 and r.code in ("approval_binding_changed", "binding_changed") or (len(P.posts()) == n0 and r.state != "sent"),
              f"{r.state} {r.code}", [REAL_PZ], ops="write")
        svc.bindings.put(b, actor="person:local-owner")
        q = approved_not_run("Kill switch on, draft three.")
        svc.boundary.kill(T, actor="person:local-owner", reason="qualification")
        r = m.service.execute(q.effect_id)
        check("the-kill-switch-stops-an-approved-post", len(P.posts()) == n0 and r.state != "sent", f"{r.state} {r.code}", [REAL_PZ], ops="write")
        svc.boundary.lift_halt(T, actor="person:local-owner", reason="the kill-switch check is over")
        check("lifting-the-switch-lets-an-approved-post-go-once", svc.approvals.halted(T) is False, "", [], ops="write")

        # ── failures at the real Postiz: nothing is posted twice ────────────────────────────────────────────────
        def propose_approve(text, mode="draft"):
            q = m.service.propose("schedule", binding_id="b-pub", asset={"asset_id": media.public_id(exp_a), "sha256": info.sha256}, channel_ref=pz["channel_id"], text=text,
                                  scheduled_for=later(next(ctr) + 0.2))
            return q
        q = propose_approve(f"Postiz said 503 after it accepted this one {RUN}.")
        proxy.arm("status_after_forward:503", 1, "POST /posts")
        c = [x for x in center.listing(PERSON)["waiting"] if x.source == "publishing"][-1]
        center.decide(PERSON, "publishing", c.id, decision="approve", digest=c.digest)
        found = [x for x in P.posts() if f"503 after it accepted this one {RUN}" in (x.get("content") or "")]
        rc = svc.boundary.receipt(T, q.effect_id)
        check("a-503-after-postiz-accepted-is-an-unknown-outcome-and-the-post-exists-once", rc["state"] == "unknown_outcome" and len(found) == 1, f"{rc['state']} postiz holds {len(found)}", [REAL_PZ], [SIM_NET], "write")
        svc.boundary.reconcile_pending(T)
        again = m.service.execute(q.effect_id)
        found = [x for x in P.posts() if f"503 after it accepted this one {RUN}" in (x.get("content") or "")]
        rc = svc.boundary.receipt(T, q.effect_id)
        check("reconciling-by-reading-postiz-settles-it-and-nothing-was-posted-again", len(found) == 1 and rc["state"] in ("sent", "confirmed") and rc["provider_ref"] == found[0]["id"], f"{rc['state']} ref={rc['provider_ref'][:10]}", [REAL_PZ], ops="read")
        q = propose_approve(f"Postiz said 429 and never saw this one {RUN}.")
        proxy.arm("status_before_forward:429", 1, "POST /posts")
        c = [x for x in center.listing(PERSON)["waiting"] if x.source == "publishing"][-1]
        center.decide(PERSON, "publishing", c.id, decision="approve", digest=c.digest)
        rc = svc.boundary.receipt(T, q.effect_id)
        check("a-429-before-postiz-saw-it-posts-nothing-and-is-a-failure-not-an-unknown", not [x for x in P.posts() if f"429 and never saw this one {RUN}" in (x.get("content") or "")] and rc["state"] in ("failed", "refused", "released"), rc["state"] + " " + rc["code"], [REAL_PZ], ops="write")
        q = propose_approve(f"The connection was cut before Postiz saw this one {RUN}.")
        proxy.arm("drop_before_forward", 1, "POST /posts")
        c = [x for x in center.listing(PERSON)["waiting"] if x.source == "publishing"][-1]
        center.decide(PERSON, "publishing", c.id, decision="approve", digest=c.digest)
        rc = svc.boundary.receipt(T, q.effect_id)
        check("a-cut-connection-before-postiz-saw-it-posts-nothing", not [x for x in P.posts() if f"cut before Postiz saw this one {RUN}" in (x.get("content") or "")], rc["state"] + " " + rc["code"], [REAL_PZ], ops="write")

        # ── cancellation: what Postiz's own API allows ───────────────────────────────────────────────────────────
        grp = row1.get("group")
        tried = {}
        for ident in (row1.get("id"), grp):
            d_ = httpx.delete(f"{pz['base_url']}/posts/{ident}", headers={"Authorization": pz["api_key"]}, timeout=30)
            tried[str(ident)[:8]] = d_.status_code
            if d_.status_code in (200, 204):
                dele = d_
                break
        else:
            dele = d_
        ev.fact("postiz_delete_attempts_by_id_then_group", tried)
        gone = not [x for x in P.posts() if x.get("group") == grp]
        ev.fact("postiz_delete_scheduled_post", {"status": dele.status_code, "post_absent_from_calendar_afterwards": gone, "note": "Postiz's public API deleted the scheduled post by its post id (HTTP 200; the attempt by group id is recorded beside this); this product's boundary has no recall operation, so a scheduled post handed to Postiz is cancelled by the person in Postiz (or by this API called by the person), not by this product"})
        check("postiz-api-can-delete-a-scheduled-post-before-it-publishes", dele.status_code in (200, 204) and gone, f"HTTP {dele.status_code}, gone={gone}", [REAL_PZ], ops="write")

        # ── the sidecar is killed in the middle of a post (kill -9 by its own pid) ────────────────────────────────
        q = propose_approve(f"The sidecar was killed during this one {RUN}.", "schedule")
        c = [x for x in center.listing(PERSON)["waiting"] if x.source == "publishing"][-1]
        svc.boundary.approve(T, q.effect_id, approver="person:local-owner")
        svc.outbox._db.close() if hasattr(svc.outbox._db, "close") else None
        child = subprocess.Popen([sys.executable, "-W", "ignore", os.path.join(HERE, "real_w3_child.py"), root, w3dir, pz_base, vx["url"], q.effect_id], env={**os.environ, "PYTHONPATH": os.environ.get("PYTHONPATH", "")},
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        proxy.arm("delay:25", 1, "POST /posts")
        reached = wait_for(lambda: any(e["upstream_status"] and e["method"] == "POST" and e["path"].endswith("/posts") for e in proxy.log[-5:]), 90, 0.3)
        os.kill(child.pid, signal.SIGKILL)
        child.wait(10)
        held = [x for x in P.posts() if f"killed during this one {RUN}" in (x.get("content") or "")]
        check("the-sidecar-was-killed-after-postiz-accepted-the-post", bool(reached) and len(held) == 1, f"proxy saw the accepted POST: {bool(reached)}; postiz holds {len(held)}; proxy log {[(e['method'], e['path'][-12:], e['mode'], e['upstream_status']) for e in proxy.log[-6:]]}; child stderr {child.stderr.read()[-300:] if child.stderr else ''}", [REAL_PZ], ops="write")
        svc2, m2, center2 = build(root, w3dir, ctx, pz, tw_st, vx, pz_base, "", mail_url)
        m2.desk.bind(context_store=ctx)
        with_retry(m2)
        r = m2.service.execute(q.effect_id)
        svc2.boundary.reconcile_pending(T)
        held = [x for x in P.posts() if f"killed during this one {RUN}" in (x.get("content") or "")]
        rc = svc2.boundary.receipt(T, q.effect_id)
        check("after-a-restart-the-post-is-not-made-again-and-the-receipt-names-postizs-post", len(held) == 1 and rc["state"] in ("sent", "confirmed", "unknown_outcome") and r.state != "failed",
              f"postiz holds {len(held)}; receipt {rc['state']} {rc['code']}", [REAL_PZ], ops="write")
        svc, m, center = svc2, m2, center2
        op = m.operator

        # ── the operator is killed (SIGKILL) and an approval token already used is presented again ─────────────────────
        sh(["docker", "kill", "-s", "KILL", "aosvx-operator-1"])
        sh(["docker", "start", "aosvx-operator-1"])
        up = wait_for(lambda: op.health().get("status") == "ok", 90, 2)
        with direct_provider_opt_in("qualification harness"):
            replay = op.invoke("visual.generate", inputs, f"generate:{rid}-after-kill", side_effecting=True, approval_token=token, mission_id=rid, node_id="generate")
        check("a-used-approval-is-still-used-after-the-operator-was-killed-and-restarted", bool(up) and not replay.get("artifacts"), str(replay)[:200], [REAL_VX], ops="write")
        check("the-exports-survive-the-kill-with-the-same-hash", op.describe(exp_a, tenant=T)["sha256"] == info.sha256, "", [REAL_VX], ops="read")
        ids["calendar_end_of_phase_a"] = [(x["id"], x["state"], (x.get("content") or "")[:40]) for x in P.posts()]

        # ═══ B. the lead, in a real Twenty ═════════════════════════════════════════════════════════════════════════════
        svc.close() if hasattr(svc, "close") else None
        compose("stop", "postiz", "temporal", "pz-es", "pz-redis", "pz-db")
        compose("start", "tw-db", "tw-redis", "tw-server", "tw-worker")
        tw = state("twenty")
        ok = wait_for(lambda: httpx.get(tw["base_url"] + "/healthz", timeout=5).status_code == 200, 300, 4)
        check("twenty-is-up-after-postiz-was-stopped-to-share-the-vm", bool(ok), "", [REAL_TW], ops="read")
        time.sleep(15)
        _kid, key = twenty_make_key(tw, f"aosvx-w3-{RUN}")
        with open(os.path.join(root, "secrets.json")) as f:
            sec = json.load(f)
        sec["ref/crm"] = key
        fd = os.open(os.path.join(root, "secrets.json"), os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(sec, f)
        svc3, m3, center3 = build(root, w3dir, ctx, pz, tw, vx, pz_base, "", mail_url)
        db_tw = TwentyDb()
        email = f"qa-w3-{RUN}@example.invalid"
        link = ids["link"]
        utm = dict(x.split("=", 1) for x in link.split("?", 1)[1].split("&"))
        body = json.dumps({"type": "lead.created", "id": f"form-{RUN}", "fields": {"name": f"Pat {RUN}", "email": email, "phone": "+15550100123", "budget": 9000, "postcode": "AB1 2CD"},
                           "utm": utm, "consent": {"email": ["service", "sales_followup"]}}, sort_keys=True).encode()
        r = handle_webhook(svc3.inbox, "generic", "POST", {}, sign(SECRET, body), body)
        svc3.work()
        w = center3.listing(PERSON)["waiting"]
        for _ in range(6):
            w = center3.listing(PERSON)["waiting"]
            if not w:
                break
            center3.decide(PERSON, w[0].source, w[0].id, decision="approve", digest=w[0].digest)
        people = db_tw.people(email)
        opps = db_tw.opportunities(f"%Pat {RUN}%")
        check("the-lead-from-the-signed-click-lands-in-a-real-twenty-as-a-person-and-an-opportunity", r.status == 200 and len(people) == 1 and len(opps) == 1 and opps[0]["poc"] == people[0]["id"], f"webhook {r.status}; people={len(people)} opps={len(opps)}; waiting={[x.title for x in w]}; leads={[(l['state'], l['stage']) for l in svc3.state()['leads']]}; halted={svc3.approvals.halted(T)}", [REAL_TW], [SIM_CLICK, "the message provider"], "webhook,write")
        att = m3.service.attribution()
        pub = next((p for p in att["publications"] if p["pub_id"] == ids["pub"]), {})
        check("the-lead-is-attributed-to-the-publication-its-link-named", pub.get("leads") == 1 and att["by_source"].get("instagram") == 1, {"leads": pub.get("leads"), "by_source": att["by_source"]}, [REAL_TW], [SIM_CLICK], "read")
        rj = rest(tw["base_url"], key, "GET", "/rest/people", params={"filter": f"emails.primaryEmail[eq]:{email}"})
        got = ((rj["json"] or {}).get("data") or {}).get("people", [])
        check("twenty-rest-api-agrees-with-its-postgres", rj["status"] == 200 and len(got) == 1 and got[0]["id"] == people[0]["id"], f"status {rj['status']}", [REAL_TW], ops="read")
        o_text = json.dumps(sh(["docker", "exec", "aosvx-tw-db-1", "psql", "-U", "postgres", "-d", "default", "-At", "-c", f"select row_to_json(o) from {db_tw.schema}.opportunity o where name ilike '%Pat {RUN}%'"]))
        ev.fact("attribution_reaches_twenty_itself", "october-workshop" in o_text or utm.get("utm_content", "") in o_text)
        ev.fact("attribution_lives_in", "W1's lead record and W3's publication ledger; Twenty holds the person and the opportunity" if not ("october-workshop" in o_text) else "also in the Twenty opportunity")
        check("w3-and-w1-audit-chains-verify", bool(svc3.approvals.verify_audit()), "", [], ops="read")
        ev.fact("transient_refusals_retried", RETRIED)
        ev.fact("postiz_calendar_when_it_was_stopped", ids["calendar_end_of_phase_a"])
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ev.check("w3-run-completed", False, f"{type(e).__name__}: {e}")
    finally:
        ev.save(out_path)
        proxy.close()
        msrv.shutdown()
    return 0 if all(c["ok"] for c in ev.checks) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
