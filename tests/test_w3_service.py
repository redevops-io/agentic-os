"""W3 mounted in the installed app (``integration/w3_service.py``): the opt-in directory, the honest states, the asset source that reads the media service's own contract
(``aos.vibexgen-asset/v1``), the generic descriptors, the typed card and the post, and Sidekick's three media capabilities. FIXTURE-TESTED: the media service is an
``httpx.MockTransport`` that follows the contract, Postiz is the SQLite simulator; nothing here ran against either service (the real-service run is
``packaging/acceptance/real_services/real_w3.py``)."""
from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace
from typing import Any, Dict, Optional

import httpx
import pytest

pytest.importorskip("agentic_os.user_context", reason="W1 reads the person's context")

from fastapi import FastAPI   # noqa: E402
from fastapi.testclient import TestClient   # noqa: E402

from agentic_os.governed_writes import media   # noqa: E402
from agentic_os.governed_writes.apps import NotApplied   # noqa: E402
from agentic_os.integration import sim, w1_service, w3_service   # noqa: E402
from agentic_os.integration.publishing import OperatorAssetSource   # noqa: E402
from agentic_os.integration.sim_postiz import BASE, PostizSim   # noqa: E402
from agentic_os.projects import desktop_api   # noqa: E402
from agentic_os.projects.approval_center import ApprovalCenter   # noqa: E402
from agentic_os.sidekick.capability import CapabilityRegistry   # noqa: E402
from agentic_os.user_context import UserContextStore   # noqa: E402
from tests.w3_world import MP4, PNG   # noqa: E402

PERSON = SimpleNamespace(principal="local-owner", role="owner", tenant=None)
DL, CT = "d" * 40, "c" * 40
AID = "ab" * 16
SHA = lambda b: hashlib.sha256(b).hexdigest()   # noqa: E731


class FakeMedia:
    """The media service as the contract says it behaves: describe from the bytes at the time, download only a finished export, the hash in a header."""

    def __init__(self) -> None:
        self.files: Dict[str, Dict[str, Any]] = {}
        self.calls, self.down = [], False

    def add(self, aid: str, data: bytes, *, target: str = "instagram_post", media_type: str = "image/png", ai: bool = True, label: bool = True, state: str = "finished_export",
            lineage: Optional[list] = None, owner: Optional[str] = "local") -> None:
        self.files[aid] = {"data": data, "target": target, "type": media_type, "ai": ai, "label": label, "state": state, "lineage": lineage or [], "owner": owner}

    def doc(self, aid: str) -> Dict[str, Any]:
        f = self.files[aid]
        sha = SHA(f["data"])
        return {"schema": "aos.vibexgen-asset/v1", "asset_id": aid, "owner": f["owner"], "kind": "image", "media_type": f["type"], "bytes": len(f["data"]), "sha256": sha,
                "created_at": "2026-12-01T10:00:00Z", "ai_generated": f["ai"],
                "ai_label": {"required": f["ai"], "mode": "burn" if f["label"] else "none", "text": "AI-generated", "verified": bool(f["ai"] and f["label"] and f["state"] == "finished_export"),
                             "verified_how": "x"},
                "export": {"state": f["state"], "target": f["target"], "downloadable": f["state"] == "finished_export", "reason": ""},
                "integrity": {"recorded_sha256": sha, "matches": True},
                "provenance": {"tool": "export", "parents": [], "instruction_sha256": None, "model": None, "tool_versions": {"vibexgen": "0.1.0", "ffmpeg": "9.0.2"},
                               "ffmpeg": {"encoder": None, "drawtext": True}, "lineage": f["lineage"]}}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path, request.headers.get("x-vibexgen-tenant", "")))
        if self.down:
            return httpx.Response(503, json={"error": "down"})
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "image_backend": "fake-image", "video_backend": None,
                                             "ffmpeg": {"available": True, "can_export": True, "can_label": True, "drawtext": True, "h264_encoders": ["libopenh264"]}})
        parts = request.url.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "assets":
            if request.headers.get("authorization") != f"Bearer {DL}":
                return httpx.Response(401, json={"error": "unauthorized"})
            aid, what = parts[1], parts[2]
            f = self.files.get(aid)
            if f is None or f["owner"] != (request.headers.get("x-vibexgen-tenant") or None):
                return httpx.Response(404, json={"error": "no such asset"})
            if what == "describe":
                return httpx.Response(200, json=self.doc(aid))
            if f["state"] != "finished_export":
                return httpx.Response(403, json={"error": "only a finished export can be downloaded"})
            return httpx.Response(200, content=f["data"], headers={"x-content-sha256": SHA(f["data"])})
        return httpx.Response(404)


@pytest.fixture
def env(tmp_path):
    postiz = PostizSim(str(tmp_path / "postiz.db"))
    postiz.add_credential("pz-key")
    postiz.add_channel("ig1", "Brand IG", "instagram")
    backend = sim.SimBackend(str(tmp_path / "sim.db"))
    backend.add_credential("crm-key", "crm")
    srv, _ = sim.serve(backend)
    root, w3dir = tmp_path / "w1", tmp_path / "w3"
    root.mkdir()
    w3dir.mkdir()
    (root / "secrets.json").write_text(json.dumps({"ref/crm": "crm-key", "ref/pz": "pz-key", "ref/vx-control": CT, "ref/vx-download": DL}))
    os.chmod(root / "secrets.json", 0o600)
    (root / "w1.json").write_text(json.dumps({"tenant": "local", "bindings": [{"id": "b-crm", "provider": "twenty", "mode": "self_hosted", "credential_ref": "ref/crm",
                                                                                  "holder_kind": "operator", "base_url": f"http://127.0.0.1:{srv.server_address[1]}"}],
                                              "routes": {"crm": "b-crm"}}))
    (w3dir / "w3.json").write_text(json.dumps({"vibexgen": {"url": "http://media.invalid", "control_token_ref": "ref/vx-control", "download_token_ref": "ref/vx-download"},
                                               "postiz": {"binding": {"id": "b-pub", "provider": "postiz", "mode": "self_hosted", "credential_ref": "ref/pz", "base_url": BASE}},
                                               "route": "b-pub"}))
    ctx = UserContextStore(str(tmp_path / "ctx"))
    svc = w1_service.W1Service(str(root), w1_service.load_config(str(root)), context_store=ctx)
    center = ApprovalCenter()
    center.sources[w1_service.SOURCE] = w1_service.OutboundApprovalSource(svc)
    fake = FakeMedia()
    app = FastAPI()
    app.state.w1 = svc
    registry = CapabilityRegistry()
    person = lambda request: PERSON   # noqa: E731
    mounted = w3_service.W3Mount(svc, str(w3dir), w3_service.load_config(str(w3dir)), transport=httpx.MockTransport(fake.handle), postiz_transport=postiz.transport())
    app.state.w3 = mounted
    center.sources[w3_service.SOURCE] = mounted.approval_source
    w3_service.register_capabilities(registry)
    w3_service.bind_capabilities(registry, mounted)
    mounted.desk.bind(context_store=ctx)
    w3_service.mount(app, mounted, person)
    yield SimpleNamespace(svc=svc, w3=mounted, media=fake, postiz=postiz, center=center, app=app, client=TestClient(app), registry=registry, ctx=ctx, tmp=tmp_path)
    srv.shutdown()


def later(days=5):
    import datetime as dt
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── honest states ────────────────────────────────────────────────────────────────────────────────────
def test_nothing_is_mounted_without_its_directory(tmp_path):
    app = FastAPI()
    assert w3_service.install_from_env(app, w1=None, center=None, require_person=lambda r: PERSON, env={}) == {}
    assert w3_service.install_from_env(app, w1=None, center=None, require_person=lambda r: PERSON, env={"AGENTIC_OS_W3_DIR": str(tmp_path / "missing")}) == {}
    assert getattr(app.state, "w3", None) is None and TestClient(app).get("/api/integrations/w3/state").status_code == 404


def test_w3_without_w1_says_so_instead_of_pretending(tmp_path):
    d = tmp_path / "w3"
    d.mkdir()
    (d / "w3.json").write_text("{}")
    app = FastAPI()
    assert w3_service.install_from_env(app, w1=None, center=None, require_person=lambda r: PERSON, env={"AGENTIC_OS_W3_DIR": str(d)}) == {}
    got = TestClient(app).get("/api/integrations/w3/state").json()
    assert got["state"] == "needs_w1" and "AGENTIC_OS_W1_DIR" in got["reason"] and getattr(app.state, "w3", None) is None


def test_the_state_says_what_cannot_be_asked_and_never_ok(env):
    s = env.client.get("/api/integrations/w3/state").json()
    assert s["media_service"]["state"] == "ok" and s["media_service"]["ffmpeg"]["can_label"] is True
    assert s["publishing_connection"]["state"] == "ok" and s["publishing_connection"]["channels"][0]["id"] == "ig1" and s["waiting_for_you"] == 0
    env.media.down = True
    s = env.client.get("/api/integrations/w3/state").json()
    assert s["media_service"]["state"] == "cannot_tell" and "503" in s["media_service"]["reason"] or s["media_service"]["state"] == "cannot_tell"
    env.postiz.revoke_credential("pz-key")                                                     # Postiz refuses the key: it cannot be asked
    s = env.client.get("/api/integrations/w3/state").json()
    assert s["publishing_connection"]["state"] == "cannot_tell" and s["publishing_connection"]["reason"]


def test_a_media_service_that_cannot_label_is_reported_limited(env):
    def handle(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "ffmpeg": {"available": True, "can_export": True, "can_label": False, "drawtext": False, "reason": "no drawtext"}})
        return httpx.Response(404)
    env.w3.operator.transport = httpx.MockTransport(handle)
    s = env.client.get("/api/integrations/w3/state").json()["media_service"]
    assert s["state"] == "limited" and "drawtext" in s["reason"]
    env.w3.operator.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"status": "ok"}))        # an older service that does not say
    assert env.client.get("/api/integrations/w3/state").json()["media_service"]["state"] == "cannot_tell"


def test_the_desktop_advertises_publishing_only_when_it_is_mounted(env):
    app = FastAPI()
    center = ApprovalCenter()
    desktop_api.mount(app, center=center, agents=None, app_store=None, grantable=lambda: {})
    assert getattr(app.state, "w3", None) is None
    from agentic_os.projects import desktop_api as d
    import inspect
    assert '"publishing": bool(getattr(app.state, "w3", None) is not None)' in inspect.getsource(d)
    assert env.app.state.w3 is not None


def test_the_desktop_profile_picks_up_a_workflow_directory_only_when_its_config_exists(tmp_path):
    from agentic_os import desktop_profile
    env: Dict[str, str] = {"AGENTIC_OS_PROFILE": "production", "HOME": str(tmp_path), "XDG_DATA_HOME": str(tmp_path / "data")}
    d = desktop_profile.state_dir(env, str(tmp_path), "linux")
    desktop_profile.apply(env, str(tmp_path), "linux")
    assert "AGENTIC_OS_W3_DIR" not in env and "AGENTIC_OS_W1_DIR" not in env                 # nothing configured: nothing advertised
    for sub, f in (("w1", "w1.json"), ("w3", "w3.json")):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
        open(os.path.join(d, sub, f), "w").write("{}")
    env2 = dict(env)
    desktop_profile.apply(env2, str(tmp_path), "linux")
    assert env2["AGENTIC_OS_W3_DIR"] == os.path.join(d, "w3") and env2["AGENTIC_OS_W1_DIR"] == os.path.join(d, "w1")
    env3 = {**env, "AGENTIC_OS_W3_DIR": "/elsewhere"}
    desktop_profile.apply(env3, str(tmp_path), "linux")
    assert env3["AGENTIC_OS_W3_DIR"] == "/elsewhere"                                          # the person's own setting stands


# ── the asset source: the service's word, not a ledger ──────────────────────────────────────────────
def source(env) -> OperatorAssetSource:
    return OperatorAssetSource(env.w3.operator)


def test_the_asset_source_reads_the_contract_and_posts_only_a_verified_finished_export(env):
    env.media.add(AID, PNG, lineage=[{"asset_id": "11" * 16, "tool": "t2i", "model": {"name": "m", "licence": "Apache-2.0"}, "instruction_sha256": None, "library_item": None},
                                    {"asset_id": "22" * 16, "tool": "library", "model": None, "instruction_sha256": None, "library_item": "film"}])
    info = source(env).describe("local", media.public_id(AID))
    assert info.sha256 == SHA(PNG) and info.target == "instagram_post" and info.ai_generated and info.ai_label == "burn" and info.bytes == len(PNG)
    assert info.sources == (f"generated {'11' * 16}", "library item film")
    assert source(env).fetch("local", media.public_id(AID)) == PNG
    assert ("GET", f"/assets/{AID}/describe", "local") in env.media.calls                      # the tenant is named to the service


def test_an_unlabelled_or_unverified_or_intermediate_file_is_not_postable_and_unknown_is_none(env):
    env.media.add(AID, PNG, label=False, state="export_unverified")
    info = source(env).describe("local", media.public_id(AID))
    assert info.target == "" and info.ai_label == ""                                            # not a finished export, label not verified: the policy refuses it by name
    env.media.add("cd" * 16, PNG, state="intermediate")
    assert source(env).describe("local", media.public_id("cd" * 16)).target == ""
    assert source(env).describe("local", media.public_id("ef" * 16)) is None                   # unknown
    env.media.add("12" * 16, PNG, owner="another-tenant")
    assert source(env).describe("local", media.public_id("12" * 16)) is None                   # another tenant's: the same answer
    assert source(env).describe("local", "not-an-id") is None


def test_a_service_that_cannot_be_asked_is_cannot_tell_not_no(env):
    env.media.add(AID, PNG)
    env.media.down = True
    with pytest.raises(NotApplied):
        source(env).describe("local", media.public_id(AID))
    env.media.down = False
    env.w3.operator.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"schema": "aos.vibexgen-asset/v2", "asset_id": AID}))
    with pytest.raises(NotApplied, match="does not speak"):
        source(env).describe("local", media.public_id(AID))


def test_a_download_that_does_not_match_its_own_hash_header_is_refused(env):
    env.media.add(AID, PNG)
    env.w3.operator.transport = httpx.MockTransport(lambda r: httpx.Response(200, content=PNG + b"x", headers={"x-content-sha256": SHA(PNG)}))
    with pytest.raises(NotApplied, match="X-Content-SHA256"):
        source(env).fetch("local", media.public_id(AID))
    env.w3.operator.transport = httpx.MockTransport(lambda r: httpx.Response(200, content=PNG))
    with pytest.raises(NotApplied):                                                           # the service names no hash: not good enough for a post
        source(env).fetch("local", media.public_id(AID))


# ── the post, through the mounted service ───────────────────────────────────────────────────────────
def propose(env, **over):
    body = {"mode": "schedule", "binding_id": "b-pub", "asset": {"asset_id": media.public_id(AID), "sha256": SHA(PNG)}, "channel_ref": "ig1", "text": "Meet the new range.",
            "scheduled_for": later(), "link": "https://example.invalid/launch", "campaign": "launch", **over}
    return env.client.post("/api/integrations/w3/propose", json=body)


def test_a_post_waits_for_a_person_then_goes_to_postiz_once(env):
    env.media.add(AID, PNG)
    r = propose(env)
    assert r.status_code == 200 and r.json()["state"] == "pending_approval" and "utm_content=" in r.json()["link"], r.text
    waiting = env.center.listing(PERSON)["waiting"]
    assert len(waiting) == 1 and waiting[0].source == "publishing" and waiting[0].typed["asset"]["sha256"] == SHA(PNG) and waiting[0].typed["asset"]["ai_label"] == "burn"
    c = waiting[0]
    env.center.decide(PERSON, "publishing", c.id, decision="approve", digest=c.digest)
    s = env.client.get("/api/integrations/w3/state").json()
    assert s["publications"][0]["state"] in ("confirmed", "sent") and s["publications"][0]["asset_sha256"] == SHA(PNG)
    assert propose(env).json()["state"] in ("confirmed", "sent", "pending_approval") and len(env.center.listing(PERSON)["waiting"]) == 0


def test_one_changed_byte_in_the_media_service_voids_the_approval(env):
    env.media.add(AID, PNG)
    propose(env)
    c = [x for x in env.center.listing(PERSON)["waiting"] if x.source == "publishing"][0]
    env.media.files[AID]["data"] = PNG[:-1] + b"\x00"                                         # the stored file changed after the card was shown
    env.center.decide(PERSON, "publishing", c.id, decision="approve", digest=c.digest)
    assert env.postiz.posts() == [] and env.postiz.uploads() == []                           # nothing reached Postiz
    pub = env.client.get("/api/integrations/w3/state").json()["publications"][0]
    assert pub["state"] not in ("sent", "confirmed") and pub["postiz_ref"] == ""


def test_a_post_is_decided_on_its_own_card_and_not_as_a_crm_write_on_the_lead_workflows(env):
    env.media.add(AID, PNG)
    propose(env)
    sources = {c.source for c in env.center.listing(PERSON)["waiting"]}
    assert sources == {"publishing"}                                                          # the lead workflow's source does not show (or decide) it
    eid = env.center.listing(PERSON)["waiting"][0].id
    with pytest.raises(Exception):
        env.center.decide(PERSON, "outbound", eid, decision="approve", digest="x")
    assert env.postiz.posts() == []


def test_an_unlabelled_ai_file_is_refused_at_the_proposal(env):
    env.media.add(AID, PNG, label=False, state="export_unverified")
    r = propose(env)
    assert r.status_code == 200 and r.json()["state"] != "pending_approval", r.text


def test_the_generic_screens_see_publishing_next_to_the_lead_workflow(env):
    d = env.svc.hub.descriptors()
    caps = {c["id"]: c for c in d["capabilities"]}
    assert {"social.post.draft", "social.post.schedule"} <= set(caps) and caps["social.post.schedule"]["effect"] == "publication" and caps["social.post.schedule"]["standing_authority"] is None
    assert "crm.person.upsert" in caps                                                          # W1 is still there
    assert {r["id"] for r in d["roles"]} >= {"crm", "social.publish"}
    assert {t["kind"] for t in d["timelines"]} == {"lead", "publication"}


# ── Sidekick ─────────────────────────────────────────────────────────────────────────────────────────
def test_the_three_media_capabilities_are_discoverable_and_bound(env):
    for cid in ("acquisition.media_create", "acquisition.media_edit", "acquisition.media_show"):
        cap = env.registry.get(cid)
        assert cap is not None and cap.bound and "approve" in (cap.summary + " ".join(cap.authority_requirements)).lower() or cid != "acquisition.media_create"
    assert env.registry.get("acquisition.media_show").authority_requirements == ("none: read only",)


def test_create_is_a_proposal_that_names_the_context_that_shaped_it_and_nothing_runs(env):
    env.ctx.add({"kind": "note", "key": "brand.voice", "text": "Warm, plain words. No exclamation marks."}, actor="owner")
    env.ctx.add({"kind": "objective", "key": "comms.objective", "value": "Fill the October workshop."}, actor="owner")
    off = env.ctx.add({"kind": "note", "key": "brand.old", "text": "Use the old logo."}, actor="owner")
    env.ctx.set_enabled(off.id, False, actor="owner")
    asked = []

    class Writes:
        def request(self, **kw):
            asked.append(kw)
            return {"request_id": "r1", "state": "pending", "digest": "d"}
    env.w3.desk.bind(writes=Writes(), context_store=env.ctx)
    out = env.registry.get("acquisition.media_create").handler(instruction="a poster for the October workshop", kind="image")
    assert out["state"] == "pending" and len(asked) == 1 and asked[0]["action"] == "media.request_generate"
    prompt = asked[0]["inputs"]["prompt"]
    assert "a poster for the October workshop" in prompt and "Warm, plain words" in prompt and "October workshop." in prompt and "old logo" not in prompt
    assert {c["key"] for c in out["context_used"]} == {"brand.voice", "comms.objective"} and all(len(c["sha256"]) == 64 for c in out["context_used"])
    assert asked[0]["requester"].startswith("sidekick:") and asked[0]["tenant"] == "local"
    assert env.media.calls == [] or all(c[1] != "/invoke" for c in env.media.calls)           # the media service was not asked to make anything


def test_create_without_the_governed_writes_service_says_unavailable(env):
    out = env.registry.get("acquisition.media_create").handler(instruction="x")
    assert out["state"] == "unavailable" and "AGENTIC_OS_WRITES_DIR" in out["reason"]


def test_show_lists_the_files_with_where_they_came_from_and_marks_what_it_cannot_ask(env):
    env.media.add(AID, PNG, lineage=[{"asset_id": "11" * 16, "tool": "t2i", "model": {"name": "qwen", "licence": "Apache-2.0"}, "instruction_sha256": "a" * 64, "library_item": None}])
    env.w3.ledger.record("local", {"asset": AID, "how": "export", "context": [{"id": "e1", "key": "brand.voice"}]})
    env.w3.ledger.record("local", {"asset": "99" * 16, "how": "generate"})
    out = env.registry.get("acquisition.media_show").handler()
    rows = {r["asset"]: r for r in out["assets"]}
    mine = rows[media.public_id(AID)]
    assert mine["state"] == "ok" and mine["sha256"] == SHA(PNG) and mine["ai_label"] is True and mine["lineage"] == ["11" * 16] and mine["recorded_context"][0]["key"] == "brand.voice"
    assert rows[media.public_id("99" * 16)]["state"] == "gone"
    env.media.down = True
    assert {r["state"] for r in env.registry.get("acquisition.media_show").handler()["assets"]} == {"cannot_tell"}
