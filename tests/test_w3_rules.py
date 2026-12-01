"""W3: the platform rules, the provider policies for Postiz, Meta, TikTok and YouTube, and the property that the Postiz clients act in the production profile ONLY through the boundary.
FIXTURE-TESTED. What is not verified is recorded in the rules file as such, and these tests hold it to that.
"""
from __future__ import annotations

import yaml
import pytest

from agentic_os import dispatch_guard as dg
from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.dispatch_guard import DirectProviderRefused
from agentic_os.governed_writes import media
from agentic_os.integration.provider_policy_table import load_provider_policies
from agentic_os.integration.publishing import RULES_PATH, load_rules
from agentic_os.integrations.business.capabilities import load_connector_capabilities
from tests.outbound_world import T, binding
from tests.w3_world import W3World


@pytest.fixture
def w(tmp_path):
    return W3World(tmp_path / "w")


def test_the_local_rules_are_the_ones_the_media_ledger_already_enforces():
    r = load_rules()
    assert r.local["min_lead_s"] == media.MIN_LEAD_S and r.local["max_ahead_s"] == media.MAX_AHEAD_S                  # one definition of "never now": no drift between the two files
    assert r.local["ai_generated_requires_burned_label"] is True and r.local["no_individual_outreach"] is True and r.local["only_exported_files"] is True


def test_every_platform_figure_says_whether_it_was_read_and_none_claims_to_have_been():
    doc = yaml.safe_load(RULES_PATH.read_text())
    seen = []
    for kind, n in doc["channels"].items():
        seen.append(n["caption_max_chars"]["status"])
        seen.append(n["ai_disclosure"]["status"])
        assert n["ai_disclosure"]["set_by_this_product"] is False, kind                # the adapter sets no platform toggle; the card says so
    assert set(seen) == {"unverified"}                                                  # PROVIDER_RESTRICTIONS.md (2026-11-30) records none of these; the day one is read it is recorded with its date
    r = load_rules()
    assert r.channel("instagram-standalone").platform == "meta" and r.channel("tiktok").caption_status == "unverified"
    assert r.channel("mastodon").known is False                                         # an unknown channel kind is a warning, not a guess


def test_the_provider_policies_for_postiz_meta_tiktok_and_youtube_are_present_and_honest_about_what_was_not_read():
    by = {p.provider: p for p in load_provider_policies()}
    for name in ("postiz", "meta", "tiktok", "youtube"):
        p = by[name]
        assert p.supported_operations == ("content.publish",) and p.quotas and "NOT read" in p.terms_ref
    assert by["tiktok"].restricted and by["youtube"].restricted and by["meta"].restricted and not by["postiz"].restricted
    assert {q.name for q in by["tiktok"].quotas} == {"local_publish_rate"} and {q.name for q in by["youtube"].quotas} == {"local_upload_daily"}
    assert "PROVIDER_RESTRICTIONS" in by["tiktok"].terms_ref and "PROVIDER_RESTRICTIONS" in by["youtube"].terms_ref


def test_a_public_post_is_a_persons_decision_in_the_connector_registry():
    reg = load_connector_capabilities()
    cap = reg["providers"]["postiz"]["capabilities"]["content.publish"]
    assert cap["human_required"] is True and cap["write"] is True


def test_a_connection_to_tiktok_or_youtube_has_no_adapter_yet_so_the_boundary_posts_nothing(w):
    for prov in ("tiktok", "youtube"):
        w.bindings.put(binding(f"b-{prov}", prov), actor="owner")
        a = dict(binding_id=f"b-{prov}", text="hello", channel_ref="x", idempotency_key=f"k-{prov}-1")
        assert w.call("social.post.publish", a).status is GatewayStatus.PENDING_APPROVAL
        w.approve(a)
        r = w.call("social.post.publish", a)
        assert r.output["state"] == "refused" and r.output["code"] == "no_adapter"
    assert w.postiz.attempts() == []


def test_the_postiz_client_acts_in_the_production_profile_only_through_the_boundary(w, monkeypatch):
    monkeypatch.delenv(dg.ENV_OPT_IN, raising=False)                                    # the suite's ambient opt-in is removed: this is what a packaged app has
    monkeypatch.setenv("AGENTIC_OS_PROFILE", "production")
    dg.clear_direct_audit()
    client = media.PostizClient("http://postiz.invalid/public/v1", "sim-key-pub", transport=w.postiz.transport())
    with pytest.raises(DirectProviderRefused):
        client.upload(b"x", "x.png", "image/png")
    with pytest.raises(DirectProviderRefused):
        client.create_post(kind="draft", when="2027-01-20T10:00:00.000Z", channel="ig1", caption="x", media=None)
    assert w.postiz.posts() == [] and w.postiz.uploads() == []
    a = w.pargs("schedule")                                                             # the same effect through the boundary: its adapter's ticket satisfies the client's own guard
    r = w.run_to_end("schedule", a)
    assert r.output["state"] == "sent" and len(w.postiz.posts()) == 1 and len(w.postiz.uploads()) == 1
    assert all(row["decision"] != "allowed_unticketed" for row in dg.direct_audit() if row["profile"] == "production")


def test_the_inventory_has_the_new_capabilities_guarded_and_the_older_post_path_kept_not_deleted():
    """Nothing was removed: ``media_capabilities`` keeps ``social.request_post`` (a proposal performed by GovernedWrites after a person approves) and ``governed_writes/media.py`` keeps
    ``perform_post``. They are superseded for new use by ``social.post.draft`` and ``social.post.schedule`` and stay classified as they were until the owner retires them."""
    import pathlib
    inv = yaml.safe_load((pathlib.Path(__file__).resolve().parents[1] / "agentic_os/integration/boundary_inventory.yaml").read_text())
    rows = {(r["path"], r["symbol"]): r for r in inv["rows"]}
    for cap in ("social.post.draft", "social.post.schedule"):
        r = rows[("agentic_os/agent_gateway/publishing_capabilities.py", cap)]
        assert r["enforcement"] == "GUARDED" and r["effect"] == "publish" and r["evidence"]
    assert rows[("agentic_os/agent_gateway/media_capabilities.py", "<capabilities>")]["enforcement"] == "LEGACY-PROPOSE-ONLY"
    assert any(r["path"] == "agentic_os/governed_writes/media.py" and r["enforcement"] == "EQUIVALENT" for r in inv["rows"])
    assert "social.request_post" in pathlib.Path(__file__).resolve().parents[1].joinpath("agentic_os/agent_gateway/media_capabilities.py").read_text()


def test_the_proposed_vibexgen_profile_is_applied_only_to_the_compose_file_and_the_launcher_list_and_to_no_release_file():
    """On the VibeXGen phase 1 branch the proposal IS applied (the `media` profile and its INSTALLABLE_APPS row); the release files (gate, spec, tauri config) still do not mention it."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    spec = yaml.safe_load((root / "docs/integrations/vibexgen_app.proposed.yaml").read_text())
    assert spec["status"] == "proposal" and spec["applied"] is False
    assert "@sha256:" not in spec["compose_profile"]["image"] and "<tag>" in spec["compose_profile"]["image"]                  # no digest, no tag: nothing was built
    assert spec["compose_profile"]["ports"][0].startswith("127.0.0.1:")                                                         # loopback only
    compose = (root / "deploy/apps/compose.yml").read_text()
    launcher = (root / "deploy/launcher/src-tauri/src/main.rs").read_text()
    assert "vibexgen-operator:" in compose and "profile: \"media\"" in launcher and "127.0.0.1:${VIBEXGEN_OPERATOR_PORT" in compose
    for path in ("packaging/distribution-gate.json", "packaging/redevops-sidecar.spec", "deploy/launcher/src-tauri/tauri.conf.json"):
        assert "vibexgen" not in (root / path).read_text().lower(), path                                                       # and no release file mentions it
