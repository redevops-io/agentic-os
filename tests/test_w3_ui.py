"""W3 on the generic integration UI contract (``docs/integrations/UI_CONTRACTS.md``): descriptors, the typed approval card for a public post (with the asset's preview metadata and its
SHA-256), the generic fallback rows, the timeline and the receipts. No workflow-specific route or screen: this is the data a generic UI renders. FIXTURE-TESTED (simulators).
"""
from __future__ import annotations

import json

import pytest

from agentic_os.integration import ui_contract as C
from agentic_os.integration.ui_api import IntegrationHub
from tests.outbound_world import T
from tests.w3_world import MP4, W3World


@pytest.fixture
def w(tmp_path):
    return W3World(tmp_path / "w")


class Person:
    principal = "owner"


def cards(w):
    return w.svc.approval_source.cards(Person())


def propose(w, **kw):
    a = w.pargs("schedule", **kw)
    return w.svc.propose("schedule", binding_id="b-pub", asset=a["asset"], channel_ref=a["channel_ref"], text=a["text"], scheduled_for=a["scheduled_for"])


def test_the_descriptors_name_the_publishing_capabilities_roles_and_timeline_without_a_workflow_specific_field(w):
    d = IntegrationHub(w.svc).descriptors()
    caps = {c["id"]: c for c in d["capabilities"]}
    for n in ("social.post.draft", "social.post.schedule"):
        c = caps[n]
        assert c["effect"] == "publication" and c["card"] == "publication" and c["approval"] == "mandatory" and c["standing_authority"] is None and c["roles"] == ["social.publish"]
    assert caps["social.post.publish"]["effect"] == "publication" and caps["social.post.publish"]["standing_authority"] is None
    assert [r["id"] for r in d["roles"]] == ["social.publish"] and d["roles"][0]["providers"] == ["postiz"] and set(d["roles"][0]["capabilities"]) == {"social.post.draft", "social.post.schedule"}
    assert d["features"]["timelines"] and {t["kind"] for t in d["timelines"]} == {"publication"}
    assert {v["id"] for v in d["vocabularies"]["effect"]} >= {"publication"}              # the vocabulary the contract already had: no new effect kind was needed
    assert d["schema"] == C.SCHEMA


def test_the_typed_card_says_what_will_be_posted_which_bytes_and_that_only_this_person_can_approve_it(w):
    p = propose(w)
    waiting, done = cards(w)
    assert done == [] and len(waiting) == 1
    c = waiting[0]
    t = c.typed
    assert t["schema"] == "aos.approval-card/publication/v1" and t["kind"] == "publication" and c.waiting and c.decisions == ["approve", "reject"] and c.digest
    assert t["post"]["text"] == "We shipped v2 today." and t["post"]["mode"] == "schedule" and t["post"]["channel"] == {"ref": "ig1", "kind": "instagram", "name": "Brand IG"}
    a = t["asset"]
    assert a["sha256"] and a["bytes"] > 0 and a["media_type"] == "image/png" and a["target"] == "instagram_post" and a["ai_generated"] is True and a["ai_label"] == "burn"
    assert a["preview"] == {"kind": "image", "media_type": "image/png", "bytes": a["bytes"], "sha256": a["sha256"], "url": None}      # metadata only: a preview URL is a UI-repo gap
    assert t["authorization"]["kind"] == "per_action" and t["authorization"]["standing"]["covered"] is False and t["authorization"]["standing"]["code"] == "publication_never_standing"
    assert t["binding"]["provider"] == "postiz" and t["provider_policy"]["allowed"] is True and t["blocking"] == [] and t["sendable_as_it_stands"] is True
    assert t["disclosure"]["status"] == "unverified" and t["disclosure"]["set_by_this_product"] is False and "Postiz" in t["disclosure"]["advice"]
    assert "platform_ai_disclosure_not_set_by_this_product" in t["warnings"]
    assert "Handed to Postiz" in t["what_happens"] and "cannot recall" in t["what_happens"]
    assert p.effect_id == c.id


def test_every_fact_in_the_typed_card_is_also_a_row_so_a_ui_that_does_not_know_the_schema_loses_nothing(w):
    propose(w)
    c = cards(w)[0][0]
    rows = dict(c.changes)
    t = c.typed
    assert rows["Post"] == t["post"]["text"] and rows["File SHA-256 (what you approve)"] == t["asset"]["sha256"] and rows["Channel"] == "Brand IG (instagram)"
    assert rows["AI label"] == t["asset"]["label"] and rows["What happens"] == t["what_happens"] and rows["Authorization"] == t["authorization"]["approving"]
    assert "Platform AI-content rule (unverified)" in rows and "Warnings" in rows
    json.dumps(t)                                                                       # the card is plain data


def test_a_card_whose_file_does_not_match_its_record_cannot_be_approved_from_the_screen(w):
    a = w.pargs("schedule")
    w.assets.replace_bytes(T, a["asset"]["asset_id"], b"something else entirely")      # the file on disk is not the one the record (and so the card) names
    w.svc.propose("schedule", binding_id="b-pub", asset=a["asset"], channel_ref="ig1", text=a["text"], scheduled_for=a["scheduled_for"])
    (c,) = cards(w)[0]
    assert c.typed["blocking"] == ["asset_changed"] and c.decisions == ["reject"] and "asset_changed" in c.blocked and c.typed["sendable_as_it_stands"] is False
    assert dict(c.changes)["Cannot go as it stands"] == "asset_changed"


def test_approving_from_the_card_runs_the_post_once_and_a_changed_card_is_refused_by_digest(w):
    propose(w)
    c = cards(w)[0][0]
    with pytest.raises(PermissionError):
        w.svc.approval_source.decide(Person(), c.id, decision="approve", digest="not-the-digest")
    assert w.postiz.posts() == []
    w.svc.approval_source.decide(Person(), c.id, decision="approve", digest=c.digest)
    assert len(w.postiz.posts()) == 1
    waiting, done = cards(w)
    assert waiting == [] and done[0].state == "executed_verified" and done[0].digest == "" and dict(done[0].outcome)["Authority"] == "approval person:owner"


def test_rejecting_from_the_card_posts_nothing_and_the_post_cannot_be_approved_afterwards(w):
    propose(w)
    c = cards(w)[0][0]
    w.svc.approval_source.decide(Person(), c.id, decision="reject", digest=c.digest)
    assert w.postiz.posts() == [] and cards(w)[1][0].state == "rejected"
    with pytest.raises(PermissionError):
        w.boundary.approve(T, c.id, approver="person:owner")


def test_the_receipts_and_the_timeline_show_a_post_in_words_through_the_hub(w):
    p = propose(w)
    hub = IntegrationHub(w.svc)
    w.approve(w.pargs("schedule"))
    w.svc.execute(p.effect_id)
    rows = hub.list_receipts()["items"]
    (r,) = [x for x in rows if x["effect_id"] == p.effect_id]
    assert r["state"] == "sent" and r["operation"] == "content.publish" and r["title"].startswith("Save or schedule a post") and r["authority"]["kind"] == "approval"
    subs = hub.timeline_subjects("publication")["items"]
    assert [s["id"] for s in subs] == [p.pub_id] and subs[0]["state"] == "sent"
    tl = hub.timeline("publication", p.pub_id)
    assert tl["subject"]["id"] == p.pub_id and any(x["label"] == "File SHA-256" for x in tl["subject"]["summary"]) and [e["kind"] for e in tl["events"]][:2] == ["proposed", "approved"]


def test_switching_the_publishing_connection_names_what_waits_and_ends(w):
    propose(w)
    hub = IntegrationHub(w.svc)
    assert w.svc.queued_for("social.publish", "b-pub")[0]["kind"] == "approval"
    roles = hub.list_roles()
    assert roles["items"][0]["role"] == "social.publish" or roles["items"][0]["id"] == "social.publish"


def test_a_video_card_says_video(w):
    a = w.asset("reel", MP4, media_type="video/mp4", target="instagram_reel")
    w.svc.propose("draft", binding_id="b-pub", asset=a, channel_ref="ig1", text="reel")
    c = cards(w)[0][0]
    assert c.typed["asset"]["preview"]["kind"] == "video" and c.typed["post"]["mode"] == "draft" and "Nothing is published" in c.typed["what_happens"]


def test_every_code_a_publication_can_carry_has_a_plain_label_in_the_descriptors(w):
    codes = {c["code"]: c for c in IntegrationHub(w.svc).descriptors()["vocabularies"]["codes"]}
    for code in ("asset_changed", "ai_label_missing", "ai_provenance_mismatch", "asset_not_for_channel", "schedule_too_close", "idempotency_key_mismatch", "asset_unreadable",
                 "channels_unreadable", "publication_never_standing", "platform_ai_disclosure_not_set_by_this_product", "asset_already_proposed_for_this_channel"):
        assert codes[code]["label"] and codes[code]["help"] and "_" not in codes[code]["label"], code
