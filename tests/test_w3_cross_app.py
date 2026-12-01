"""W3 across apps: a VibeXGen-shaped asset arrives through the existing cross-app contract (a ``visual.export`` result, as ``vx-vibexgen-app/tests/test_cross_app.py`` and
``apps/social-autopilot`` already exchange it), is published to a simulated Postiz through the boundary, a tracked link is "clicked" and the visitor's form arrives as a signed
webhook, and the lead lands in W1 with the campaign it came from. FIXTURE-TESTED: simulators and synthetic files; no network, no account, nothing is published.

The optional last test runs the REAL VibeXGen (its operator handlers, fake image backend, a real ffmpeg) to make the export; it needs ``VIBEXGEN_SRC=<vibexgen-app>/src``.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
from pathlib import Path

import httpx
import pytest

pytest.importorskip("agentic_os.user_context", reason="W1 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from agentic_os.agent_gateway.contracts import GatewayStatus   # noqa: E402
from agentic_os.governed_writes import media   # noqa: E402
from agentic_os.integration.outbound import Refused   # noqa: E402
from agentic_os.integration.publishing import LedgerAssetSource, asset_from_visual_export, parse_utm   # noqa: E402
from agentic_os.user_context import UserContextStore   # noqa: E402
from tests.outbound_world import T   # noqa: E402
from tests.w1_world import SECRET   # noqa: E402
from tests.w3_world import W3World   # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(200)) * 3
RAW = "0123456789abcdef0123456789abcdef"                       # an asset id as VibeXGen writes it (32 hex)


def export_result(data: bytes = PNG, *, ai: bool = True, label: str = "burn", target: str = "instagram_post", raw: str = RAW, ok: bool = True, status: str = "ok") -> dict:
    """What ``visual.export`` returns (``vibexgen/visual_operator.h_export``): one artifact, its validation, whether a model had a part in it and how it was labelled."""
    return {"status": status, "artifacts": [{"asset": raw, "kind": "image", "media_type": "image/png", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}],
            "validation": {"ok": ok, "problems": []}, "ai_generated": ai, "ai_label": label if ai else "none", "target": target}


class Studio:
    """The media service (VibeXGen's operator app): a download route that checks the token and the tenant header, over ``MockTransport``."""
    def __init__(self, files: dict) -> None:
        self.files, self.calls = dict(files), []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path, request.headers.get("x-vibexgen-tenant")))
        if request.headers.get("authorization") != "Bearer " + "d" * 40:
            return httpx.Response(401)
        raw = request.url.path.split("/")[2]
        return httpx.Response(200, content=self.files[raw]) if raw in self.files else httpx.Response(404)

    def operator(self):
        return media.VibexgenOperator("http://studio.test", "c" * 40, "d" * 40, transport=httpx.MockTransport(self.handle))


@pytest.fixture
def world(tmp_path):
    studio = Studio({RAW: PNG})
    ledger = media.Ledger(tmp_path)
    source = LedgerAssetSource(ledger, studio.operator())
    w = W3World(tmp_path / "w", assets=source)
    ctx = UserContextStore(str(tmp_path / "ctx"))
    w.use_context(ctx)
    w.studio, w.ledger = studio, ledger
    return w


def form_submit(w: W3World, n: int, click_url: str, *, sign: bool = True):
    """The visitor followed the tracked link and filled the form on the landing page: a signed ``lead.created`` carrying the link's utm parameters."""
    body = json.dumps({"type": "lead.created", "id": f"form-{n}", "fields": {"name": f"Pat Example{n}", "email": f"visitor{n}@example.invalid", "budget": 9000},
                       "utm": parse_utm(click_url), "consent": {"email": ["service", "sales_followup"]}}, sort_keys=True).encode()
    return w.post(body) if sign else w.post(body, headers={})


# ═══ the contract ═══════════════════════════════════════════════════════════════════════════════════════
def test_the_export_is_accepted_by_the_same_rule_social_autopilot_applies(tmp_path):
    """``apps/social-autopilot/core._visual_media`` and ``asset_from_visual_export`` accept and refuse the same exports."""
    sys.path.insert(0, str(ROOT / "apps"))
    try:
        social = importlib.import_module("social-autopilot.core")
    finally:
        sys.path.remove(str(ROOT / "apps"))
    good = export_result()
    cases = {
        "good": good, "not_ok": export_result(status="failed"), "invalid": export_result(ok=False), "unlabelled_ai": export_result(label="none"),
        "plain_not_ai": export_result(ai=False), "two_files": {**good, "artifacts": good["artifacts"] * 2}, "no_file": {**good, "artifacts": []}, "not_a_dict": None,
    }
    for name, export in cases.items():
        theirs, _why = social._visual_media(export)
        (tmp_path / name).mkdir()
        try:
            mine = asset_from_visual_export(export, T, media.Ledger(tmp_path / name))
        except Refused:
            mine = None
        assert (theirs is not None) == (mine is not None), name
        if mine is not None:
            assert mine.sha256 == theirs[0]["sha256"] and mine.ai_generated == theirs[0]["ai_generated"], name


def test_a_vibexgen_export_enters_the_ledger_as_a_file_of_this_tenant_with_its_label_and_provenance(world):
    info = asset_from_visual_export(export_result(), T, world.ledger)
    assert info.asset_id == media.public_id(RAW) and info.sha256 == hashlib.sha256(PNG).hexdigest() and info.ai_generated and info.ai_label == "burn" and info.target == "instagram_post"
    assert world.ledger.get(T, RAW)["how"] == "export" and world.ledger.get("another-tenant", RAW) is None            # a file the tenant did not make does not exist for it
    assert world.assets.describe("another-tenant", info.asset_id) is None


# ═══ the whole flow ═════════════════════════════════════════════════════════════════════════════════════
def test_generated_asset_to_approved_post_to_clicked_link_to_lead_in_w1(world):
    w = world
    info = asset_from_visual_export(export_result(), T, w.ledger)
    asset = {"asset_id": info.asset_id, "sha256": info.sha256}
    when = w.when(5)
    # 1. the proposal: nothing reaches Postiz; the person is shown the post, the file's SHA-256 and the AI label
    p = w.svc.propose("schedule", binding_id="b-pub", asset=asset, channel_ref="ig1", text="Founder mistakes, episode 3 {link}", scheduled_for=when, campaign="startupblunders",
                      link="https://example.invalid/blunders")
    assert p.state == "pending_approval" and w.postiz.posts() == [] and w.postiz.uploads() == []
    [card] = w.svc.approval_source.cards(type("Person", (), {"principal": "owner"})())[0]
    assert card.typed["schema"] == "aos.approval-card/publication/v1" and card.typed["asset"]["sha256"] == info.sha256 and "burned into the picture" in card.typed["asset"]["label"]
    assert ("File SHA-256 (what you approve)", info.sha256) in card.changes
    # 2. the person approves exactly this; the post is handed to Postiz once, with the exact bytes
    w.svc.approval_source.decide(type("Person", (), {"principal": "owner"})(), card.id, decision="approve", digest=card.digest)
    (post,) = w.postiz.posts()
    (up,) = w.postiz.uploads()
    assert post["state"] == "QUEUE" and up["sha256"] == info.sha256 and post["image"][0]["id"] == up["id"]
    assert p.link in post["content"] and w.boundary.receipt(T, p.effect_id)["state"] == "sent"
    assert [c[1] for c in w.studio.calls if c[1].endswith("/download")] and all(c[2] == T for c in w.studio.calls)         # the file was asked for as this tenant's
    # 3. Postiz publishes at the time; a visitor follows the tracked link and submits the form
    assert w.postiz.publish_due(w.clock.t + 6 * 86400) == [post["id"]]
    assert parse_utm(p.link)["utm_content"] == p.pub_id and parse_utm(p.link)["utm_source"] == "instagram"
    assert form_submit(w, 1, p.link).status == 200 and w.work()["done"] == 1
    # 4. the lead is in W1 with its campaign
    lead = w.lead_by_n_email("visitor1@example.invalid") if hasattr(w, "lead_by_n_email") else w.w1.lead_by_email(T, "visitor1@example.invalid")
    assert lead["utm"] == parse_utm(p.link) and lead["source"] == "form"
    kinds = [e["kind"] for e in w.w1.timeline(T, lead["lead_id"])]
    assert kinds[:2] == ["received", "identity_resolved"]
    rep = w.svc.attribution()
    (row,) = rep["publications"]
    assert row["pub_id"] == p.pub_id and row["leads"] == 1 and row["lead_ids"] == [lead["lead_id"]] and row["state"] == "sent" and row["postiz_ref"] == post["id"]
    assert rep["by_source"] == {"instagram": 1} and rep["unattributed_leads"] == []


def test_a_lead_that_did_not_come_from_a_post_is_counted_by_source_and_attributed_to_none(world):
    w = world
    assert form_submit(w, 2, "https://example.invalid/blunders?utm_source=newsletter&utm_campaign=launch").status == 200
    assert form_submit(w, 3, "https://example.invalid/blunders?utm_source=instagram&utm_content=pub-doesnotexist").status == 200
    w.work()
    rep = w.svc.attribution()
    assert rep["publications"] == [] and len(rep["unattributed_leads"]) == 2 and rep["by_source"] == {"newsletter": 1, "instagram": 1}


def test_a_form_that_is_not_signed_is_refused_and_no_lead_exists(world):
    w = world
    r = form_submit(w, 4, "https://example.invalid/x?utm_source=instagram", sign=False)
    assert r.status in (401, 403) and w.work()["done"] == 0 and w.w1.leads(T) == []


def test_the_exported_file_is_posted_only_if_the_media_service_gives_back_the_same_bytes(world):
    w = world
    info = asset_from_visual_export(export_result(), T, w.ledger)
    asset = {"asset_id": info.asset_id, "sha256": info.sha256}
    p = w.svc.propose("draft", binding_id="b-pub", asset=asset, channel_ref="ig1", text="draft")
    w.approve(w.pargs("draft", asset=asset, text="draft"))
    w.studio.files[RAW] = PNG[:-1] + b"\x00"                                           # the media service now holds other bytes under the same id
    r = w.svc.execute(p.effect_id)
    assert r.state == "refused" and r.code == "asset_changed" and w.postiz.posts() == [] and w.postiz.uploads() == []


def test_an_ai_export_without_the_burned_label_never_enters_the_ledger_and_cannot_be_proposed(world):
    w = world
    with pytest.raises(Refused) as e:
        asset_from_visual_export(export_result(label="none"), T, w.ledger)
    assert e.value.code == "ai_label_missing" and w.ledger.get(T, RAW) is None
    # a ledger entry made some other way with the label missing is refused by the policy as well
    w.ledger.record(T, {"asset": RAW, "how": "export", "target": "instagram_post", "media_type": "image/png", "bytes": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest(),
                        "ai_generated": True, "ai_label": ""})
    a = w.pargs("schedule", asset={"asset_id": media.public_id(RAW), "sha256": hashlib.sha256(PNG).hexdigest()})
    r = w.publish("schedule", a)
    assert r.output["code"] == "ai_label_missing" and w.postiz.posts() == []


def test_a_file_that_was_not_exported_for_a_platform_is_not_a_postable_file(world):
    w = world
    w.ledger.record(T, {"asset": RAW, "how": "compose", "media_type": "image/png", "bytes": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest(), "ai_generated": False})
    a = w.pargs("schedule", asset={"asset_id": media.public_id(RAW), "sha256": hashlib.sha256(PNG).hexdigest()})
    assert w.publish("schedule", a).output["code"] == "unknown_asset"                 # only a file media.export made is offered


# ═══ the real VibeXGen, when it is available ════════════════════════════════════════════════════════════
def test_a_real_vibexgen_export_flows_through_the_same_path(tmp_path):
    try:                                                              # an optional external repository: it skips with a stated reason when it is not on the path
        import vibexgen.visual_operator  # noqa: F401, PLC0415
    except ImportError:
        pytest.skip("set VIBEXGEN_SRC=<vibexgen-app>/src to run this against the real VibeXGen")
    from vibexgen.backends import Backends
    from vibexgen.backends.fake import FakeImageBackend, FakeTranscribe, FakeVideoBackend
    from vibexgen.config import Settings
    from vibexgen.media.ffmpeg import filters_of, find_ffmpeg
    from vibexgen.memory import MemoryGuard, MemoryReading
    from vibexgen.visual_operator import VisualCore, h_export, h_generate
    try:
        ffmpeg = find_ffmpeg(os.environ.get("VIBEXGEN_FFMPEG") or None)          # VIBEXGEN_FFMPEG: an ffmpeg with the drawtext filter (the AI label is burned with it)
    except Exception:  # noqa: BLE001
        pytest.skip("no ffmpeg")
    if "drawtext" not in filters_of(ffmpeg):
        pytest.skip("this ffmpeg build has no drawtext filter (the AI label is burned with it): set VIBEXGEN_FFMPEG")
    core = VisualCore(Settings(home=tmp_path / "vx"), Backends(image=FakeImageBackend(), video=FakeVideoBackend(), transcribe=FakeTranscribe(), notices=[]),
                      guard=MemoryGuard(reader=lambda: MemoryReading(200, 0, 256)), ffmpeg=ffmpeg)
    gen = h_generate(core, {"kind": "image", "prompt": "a startup founder staring at a red dashboard", "width": 128, "height": 96, "seed": 5})
    assert gen["status"] == "ok", gen
    exp = h_export(core, {"asset": gen["artifacts"][0]["asset"], "target": "instagram_post", "brand_mark": "by vibexgen.io"})
    assert exp["status"] == "ok" and exp["ai_generated"] is True and exp["ai_label"] == "burn", exp
    raw = exp["artifacts"][0]["asset"]
    data = Path(core.assets.path(raw)).read_bytes()
    assert hashlib.sha256(data).hexdigest() == exp["artifacts"][0]["sha256"]

    studio = Studio({raw: data})
    ledger = media.Ledger(tmp_path)
    w = W3World(tmp_path / "w", assets=LedgerAssetSource(ledger, studio.operator()))
    info = asset_from_visual_export(exp, T, ledger)
    a = w.pargs("schedule", asset={"asset_id": info.asset_id, "sha256": info.sha256})
    r = w.run_to_end("schedule", a)
    assert r.output["state"] == "sent"
    (up,) = w.postiz.uploads()
    assert up["sha256"] == exp["artifacts"][0]["sha256"] and up["bytes"] == len(data)
    # one flipped byte in VibeXGen's own file voids the approval
    a2 = w.pargs("schedule", asset={"asset_id": info.asset_id, "sha256": info.sha256}, channel="ig1", when=w.when(7))
    w.publish("schedule", a2)
    w.approve(a2)
    studio.files[raw] = data[:-1] + bytes([data[-1] ^ 1])
    assert w.publish("schedule", a2).output["code"] == "asset_changed" and len(w.postiz.uploads()) == 1
