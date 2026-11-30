"""Workflow W3 on the outbound boundary: a generated asset becomes a Postiz draft or scheduled post only as one person's approval of those exact bytes, on one connection,
once; and the refusals around it. FIXTURE-TESTED: the Postiz is a SQLite simulator (``integration.sim_postiz``) behind ``httpx.MockTransport``; the files are synthetic;
nothing is published anywhere and no account was used.
"""
from __future__ import annotations

import hashlib

import pytest

from agentic_os.agent_gateway.contracts import GatewayStatus
from agentic_os.integration.publishing import (
    MemoryAssetSource, canonical_when, idempotency_key_for, parse_utm, publication_id, tag_link,
)
from tests.outbound_world import T, binding
from tests.w3_world import MP4, PNG, W3World


@pytest.fixture
def w(tmp_path):
    return W3World(tmp_path / "w")


def posts(w):
    return w.postiz.posts()


def untouched(w):
    return posts(w) == [] and w.postiz.uploads() == []


def refused(r, code):
    return r.output is not None and r.output["state"] == "refused" and r.output["code"] == code


def flip_one_byte(data: bytes) -> bytes:
    b = bytearray(data)
    b[len(b) // 2] ^= 1
    return bytes(b)


# ═══ the approval names the bytes ═══════════════════════════════════════════════════════════════════════
def test_a_post_waits_for_a_person_and_the_approval_names_the_files_sha256(w):
    a = w.pargs("schedule")
    r = w.publish("schedule", a)
    assert r.status is GatewayStatus.PENDING_APPROVAL and untouched(w)
    card = w.approvals.pending(T)[0]
    asset = card["payload"]["asset"]
    assert asset["sha256"] == hashlib.sha256(PNG).hexdigest() == a["asset"]["sha256"] and asset["bytes"] == len(PNG)
    assert asset["ai_generated"] is True and asset["ai_label"] == "burn"                       # the label is the asset's own record, not the caller's word
    assert card["payload"]["mode"] == "schedule" and card["payload"]["scheduled_for"] == canonical_when(a["scheduled_for"])
    assert card["card"]["blocking"] == [] and card["operation"] == "content.publish"
    # the digest the approval is for covers the file's SHA-256: the same words with another file are another effect
    other = w.asset("other", flip_one_byte(PNG))
    r2 = w.publish("schedule", w.pargs("schedule", asset=other))
    assert r2.status is GatewayStatus.PENDING_APPROVAL
    digests = {c["effect_id"]: c["card"]["as_of"] for c in w.approvals.pending(T)}
    assert len(digests) == 2 and untouched(w)


def test_one_changed_byte_after_the_approval_voids_it_and_nothing_reaches_postiz(w):
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    w.assets.replace_bytes(T, a["asset"]["asset_id"], flip_one_byte(PNG))             # the file changed under the record; its recorded hash did not
    r = w.publish("schedule", a)
    assert refused(r, "asset_changed") and untouched(w)
    assert w.approvals.get(T, w.eid(a))["status"] == "approved"                        # the refusal cost nothing: the approval was not spent...
    assert w.receipt(a)["executed"] is False                                           # ...and nothing was done
    # asking again does not slip it through: the refusal is the effect's answer, and a changed file is a new proposal with its own hash and its own approval
    assert refused(w.publish("schedule", a), "asset_changed") and untouched(w)
    new = w.asset("a1-v2", flip_one_byte(PNG))
    b = w.pargs("schedule", asset=new)
    assert w.publish("schedule", b).status is GatewayStatus.PENDING_APPROVAL and untouched(w)


def test_a_byte_changed_between_the_check_and_the_upload_is_caught_by_the_adapter_and_nothing_is_uploaded(tmp_path):
    class Flaky(MemoryAssetSource):
        """Honest for the card and the guard's read, then a different file for the upload (a file replaced in the instant between them)."""
        def __init__(self):
            super().__init__()
            self.fetches = 0

        def fetch(self, tenant, asset_id):
            self.fetches += 1
            data = super().fetch(tenant, asset_id)
            return flip_one_byte(data) if self.fetches >= 3 else data              # 1 the card, 2 the pre-claim check (the guard reuses it), 3 the adapter's own read
    w = W3World(tmp_path / "w", assets=Flaky())
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    r = w.publish("schedule", a)
    assert r.output["state"] == "failed" and untouched(w) and w.assets.fetches == 3          # card, pre-claim check, the adapter's own read
    assert "asset_changed" in (w.outbox.get(w.eid(a))["last_error"] or "")


def test_the_file_named_must_exist_and_its_sha256_must_be_its_own(w):
    a = w.pargs("schedule")
    assert refused(w.publish("schedule", dict(a, asset={"asset_id": a["asset"]["asset_id"], "sha256": "0" * 64})), "asset_sha_mismatch")
    ghost = {"asset_id": "00000000-0000-0000-0000-000000000000", "sha256": hashlib.sha256(b"x").hexdigest()}
    assert refused(w.publish("schedule", w.pargs("schedule", asset=ghost)), "unknown_asset")
    assert w.approvals.pending(T) == [] and untouched(w)


# ═══ the AI label ═══════════════════════════════════════════════════════════════════════════════════════
def test_an_ai_generated_file_without_its_label_is_refused_and_one_with_it_goes_forward(w):
    unlabelled = w.asset("u", PNG + b"1", ai=True, label="none")
    assert refused(w.publish("schedule", w.pargs("schedule", asset=unlabelled)), "ai_label_missing")
    assert w.approvals.pending(T) == []                                              # nothing was even proposed to a person
    labelled = w.asset("l", PNG + b"2", ai=True, label="burn")
    assert w.publish("schedule", w.pargs("schedule", asset=labelled)).status is GatewayStatus.PENDING_APPROVAL
    plain = w.asset("p", PNG + b"3", ai=False)
    assert w.publish("schedule", w.pargs("schedule", asset=plain)).status is GatewayStatus.PENDING_APPROVAL      # no model had a part in it: no label is needed
    card = {c["payload"]["asset"]["asset_id"]: c["payload"]["asset"] for c in w.approvals.pending(T)}
    assert card[labelled["asset_id"]]["ai_generated"] is True and card[plain["asset_id"]]["ai_generated"] is False and card[plain["asset_id"]]["ai_label"] == ""


def test_a_file_that_says_no_model_touched_it_but_was_made_from_a_generated_one_is_refused(w):
    liar = w.asset("liar", PNG + b"4", ai=False, sources=("generated 0123456789abcdef0123456789abcdef",))
    assert refused(w.publish("schedule", w.pargs("schedule", asset=liar)), "ai_provenance_mismatch")


def test_the_label_is_checked_again_at_the_moment_of_posting(w):
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    from dataclasses import replace
    info, data = w.assets._files[(T, a["asset"]["asset_id"])]
    w.assets._files[(T, a["asset"]["asset_id"])] = (replace(info, ai_label=""), data)       # the record lost its label after the approval
    assert refused(w.publish("schedule", a), "ai_label_missing") and untouched(w)


# ═══ never now ══════════════════════════════════════════════════════════════════════════════════════════
def test_a_post_is_a_draft_or_scheduled_far_enough_ahead_and_there_is_no_publish_now(w):
    soon = w.when(days=0.005)                                                         # about seven minutes
    assert refused(w.publish("schedule", w.pargs("schedule", when=soon)), "schedule_too_close")
    assert refused(w.publish("schedule", w.pargs("schedule", when="2026-12-01T10:00:00Z")), "schedule_too_close")        # the past
    assert refused(w.publish("schedule", w.pargs("schedule", when="2027-01-20T10:00:00")), "invalid_schedule")           # no time zone
    assert refused(w.publish("schedule", w.pargs("schedule", when=w.when(days=400))), "schedule_too_far")
    d = w.pargs("draft")
    assert w.publish("draft", dict(d, scheduled_for=w.when())).status is GatewayStatus.ERROR            # a draft has no time argument: the schema refuses it
    assert w.approvals.pending(T) == [] and untouched(w)


def test_the_time_passing_before_the_post_is_made_voids_the_approval_in_effect(w):
    a = w.pargs("schedule", when=w.when(days=0.02))                                   # ~29 minutes ahead
    w.publish("schedule", a)
    w.approve(a)
    w.clock.t += 20 * 60                                                              # the person took a while: now less than 15 minutes remain
    assert refused(w.publish("schedule", a), "schedule_too_close") and untouched(w)


def test_a_draft_goes_to_postiz_as_a_draft_with_the_file_attached_and_publishes_nothing(w):
    a = w.pargs("draft")
    r = w.run_to_end("draft", a)
    assert r.output["state"] == "sent" and r.output["provider_ref"].startswith("post_")
    (post,) = posts(w)
    assert post["state"] == "DRAFT" and post["channel"] == "ig1" and post["content"] == "We shipped v2 today."
    (up,) = w.postiz.uploads()
    assert up["sha256"] == hashlib.sha256(PNG).hexdigest() and up["media_type"] == "image/png" and post["image"][0]["id"] == up["id"]
    assert w.postiz.publish_due(w.clock.t + 365 * 86400) == []                          # a draft is never published by Postiz's schedule


def test_a_scheduled_post_is_queued_at_exactly_the_approved_time(w):
    a = w.pargs("schedule", when="2027-01-20T16:00:00+02:00")                        # an offset: the same moment as 14:00Z
    r = w.run_to_end("schedule", a)
    assert r.output["state"] == "sent"
    (post,) = posts(w)
    assert post["state"] == "QUEUE" and post["publish_date"].startswith("2027-01-20T14:00:00")
    assert w.postiz.publish_due(w.clock.t) == [] and w.postiz.publish_due(w.clock.t + 6 * 86400) == [post["id"]]            # Postiz, not this product, publishes at the time


# ═══ where a file may go ════════════════════════════════════════════════════════════════════════════════
def test_a_file_goes_only_to_a_channel_of_the_kind_it_was_exported_for(w):
    a = w.asset("reel", MP4, media_type="video/mp4", target="instagram_reel")
    assert refused(w.publish("schedule", w.pargs("schedule", asset=a, channel="tt1")), "asset_not_for_channel")
    assert refused(w.publish("schedule", w.pargs("schedule", asset=a, channel="li1")), "asset_not_for_channel")
    assert refused(w.publish("schedule", w.pargs("schedule", asset=a, channel="off1")), "channel_disabled")
    assert refused(w.publish("schedule", w.pargs("schedule", asset=a, channel="nope")), "unknown_channel")
    assert w.publish("schedule", w.pargs("schedule", asset=a, channel="ig1")).status is GatewayStatus.PENDING_APPROVAL
    tt = w.asset("tt", MP4 + b"1", media_type="video/mp4", target="tiktok")
    assert w.publish("schedule", w.pargs("schedule", asset=tt, channel="tt1")).status is GatewayStatus.PENDING_APPROVAL
    assert untouched(w)


# ═══ duplicates ═════════════════════════════════════════════════════════════════════════════════════════
def test_the_same_file_channel_and_time_is_one_post_however_often_and_however_it_is_asked(w):
    a = w.pargs("schedule", when="2027-01-20T14:00:00Z")
    w.run_to_end("schedule", a)
    assert len(posts(w)) == 1
    for _ in range(3):
        again = w.publish("schedule", a)
        assert again.output["state"] == "sent"
    same_moment = dict(a, scheduled_for="2027-01-20T16:00:00+02:00")                  # the same instant written another way derives the same key
    r = w.publish("schedule", same_moment)
    assert r.status is GatewayStatus.ERROR and r.error == "idempotency_conflict"      # the gateway's own idempotency record says: same key, other arguments
    assert len(posts(w)) == 1 and len(w.postiz.uploads()) == 1
    assert idempotency_key_for(T, "b-pub", "schedule", a["asset"]["sha256"], "ig1", "2027-01-20T16:00:00+02:00") == a["idempotency_key"]


def test_another_idempotency_key_cannot_be_chosen_to_post_the_same_thing_twice(w):
    a = w.pargs("schedule")
    w.run_to_end("schedule", a)
    r = w.publish("schedule", dict(a, idempotency_key="k-a-fresh-key-1"))
    assert refused(r, "idempotency_key_mismatch") and len(posts(w)) == 1
    r = w.publish("schedule", dict(a, text="We shipped v2 today!!"))                  # the same key, other words: a conflict, not a second post
    assert r.status is GatewayStatus.ERROR and r.error == "idempotency_conflict" and len(posts(w)) == 1


def test_the_same_file_at_another_time_or_channel_is_a_new_publication_and_the_card_says_it_was_posted_before(w):
    a = w.pargs("schedule", when=w.when(5))
    w.svc.propose("schedule", binding_id="b-pub", asset=a["asset"], channel_ref="ig1", text="first", scheduled_for=a["scheduled_for"])
    later = w.svc.propose("schedule", binding_id="b-pub", asset=a["asset"], channel_ref="ig1", text="again", scheduled_for=w.when(6))
    assert later.state == "pending_approval"
    cards = w.svc.approval_source.cards(type("P", (), {"principal": "owner"})())[0]
    typed = [c.typed for c in cards if c.typed["post"]["text"] == "again"][0]
    assert "asset_already_proposed_for_this_channel" in typed["warnings"] and typed["previous_publications"]
    other = w.asset("tt", MP4, media_type="video/mp4", target="tiktok")
    assert w.svc.propose("schedule", binding_id="b-pub", asset=other, channel_ref="tt1", text="t", scheduled_for=w.when(6)).state == "pending_approval"


# ═══ authority ══════════════════════════════════════════════════════════════════════════════════════════
def test_no_grant_or_standing_policy_can_stand_in_for_a_persons_approval_of_a_public_post(w):
    a = w.pargs("schedule")
    assert w.publish("schedule", dict(a, grant_id="g-1")).status is GatewayStatus.ERROR            # the gateway's schema has no such argument
    direct = w.registry.handler("social.post.schedule")(w.request("social.post.schedule", dict(a, grant_id="g-1")), None)
    assert refused(direct, "grant_not_allowed")                                                      # and the boundary refuses it even when the gateway is skipped
    with pytest.raises(Exception) as e:                                                              # a standing policy cannot even be written for it
        w.standing.register(w.policy("p-pub", operations=("content.publish",), binding_id="b-pub", channel="instagram"), actor="owner")
    assert "human" in str(e.value).lower() or "mandatory" in str(e.value).lower() or "operation" in str(e.value).lower()
    assert untouched(w)


def test_an_approval_revoked_before_the_post_is_made_stops_it(w):
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    assert w.boundary.revoke_approval(T, w.eid(a), actor="person:owner", reason="changed my mind")
    assert refused(w.publish("schedule", a), "approval_revoked") and untouched(w)


def test_the_kill_switch_stops_an_approved_post(w):
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    w.boundary.kill(T, actor="person:owner", reason="stop")
    assert refused(w.publish("schedule", a), "halted") and untouched(w)
    assert w.publish("schedule", w.pargs("schedule", asset=w.asset("n", PNG + b"n"))).status is GatewayStatus.PENDING_APPROVAL         # proposing is not acting
    assert untouched(w)


def test_a_post_needs_its_own_approval_each_time_and_one_approval_is_one_post(w):
    a, b = w.pargs("schedule"), w.pargs("schedule", channel="yt1", asset=w.asset("yt", MP4, media_type="video/mp4", target="youtube_short"))
    w.publish("schedule", a)
    w.publish("schedule", b)
    w.approve(a)
    w.publish("schedule", b)                                                          # b was not approved
    assert posts(w) == [] or len(posts(w)) == 0
    assert w.publish("schedule", a).output["state"] == "sent" and len(posts(w)) == 1
    assert w.approvals.get(T, w.eid(a))["status"] == "consumed"


def test_the_approval_does_not_follow_a_connection_that_changed(w):
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    w.bindings.put(binding("b-pub", "postiz", w.bindings.get(T, "b-pub").mode, holder_kind=w.bindings.get(T, "b-pub").holder_kind, base_url="http://another-postiz.invalid"), actor="owner")
    assert refused(w.publish("schedule", a), "approval_binding_changed") and untouched(w)


def test_another_connection_is_another_publication_with_its_own_approval(w):
    w.bindings.put(binding("b-pub2", "postiz", w.bindings.get(T, "b-pub").mode, holder_kind=w.bindings.get(T, "b-pub").holder_kind), actor="owner")
    w.secrets.d["ref/b-pub2"] = "sim-key-pub"
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    b = w.pargs("schedule", binding="b-pub2")
    assert b["idempotency_key"] != a["idempotency_key"]
    assert w.publish("schedule", b).status is GatewayStatus.PENDING_APPROVAL and untouched(w)


def test_a_credential_revoked_at_the_provider_after_the_approval_posts_nothing(w):
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    w.postiz.revoke_credential("sim-key-pub")
    r = w.publish("schedule", a)
    assert r.status is GatewayStatus.ERROR and r.error.startswith("channels_unreadable") and untouched(w)      # cannot be decided now: nothing was claimed or spent...
    assert w.approvals.get(T, w.eid(a))["status"] == "approved" and w.row(a) is None
    w.postiz.add_credential("sim-key-pub")                                                                     # ...so when Postiz answers again the same approval makes the one post
    assert w.publish("schedule", a).output["state"] == "sent" and len(posts(w)) == 1


def test_the_providers_quota_is_enforced_and_returns_nothing_it_did_not_take(w):
    for n in range(10):                                                               # the local bound is 10 a minute
        a = w.pargs("schedule", asset=w.asset(f"q{n}", PNG + bytes([n])), when=w.when(5 + n))
        assert w.run_to_end("schedule", a).output["state"] == "sent"
    a = w.pargs("schedule", asset=w.asset("q10", PNG + b"\xff"), when=w.when(20))
    r = w.run_to_end("schedule", a)
    assert r.output["state"] == "refused" and r.output["code"].startswith("quota_exceeded") and len(posts(w)) == 10


# ═══ direct messages and individual outreach ════════════════════════════════════════════════════════════
def test_a_publishing_path_addresses_nobody(w):
    a = w.pargs("schedule")
    for extra in ({"recipient": "x@example.invalid"}, {"subject": "x@example.invalid"}, {"to": "@someone"}, {"dm": True}, {"channel": "email"}, {"purpose": "marketing"}):
        assert w.publish("schedule", dict(a, **extra)).status is GatewayStatus.ERROR, extra
    who = w.lead("service", "email", "b-pub")
    r = w.call("comms.send", dict(binding_id="b-pub", subject=who, channel="email", purpose="service", body="hello", idempotency_key="k-dm-0001"))
    assert refused(r, "unsupported_provider")                                         # a Postiz connection has no way to message a person
    legacy = w.call("social.post.publish", dict(binding_id="b-pub", text="hi", channel_ref="ig1", media_sha256="a" * 64, idempotency_key="k-legacy-1"))
    assert refused(legacy, "asset_posts_use_draft_or_schedule")                       # a SHA-256 nobody verifies is not accepted on the older capability
    assert w.approvals.pending(T) == [] and untouched(w)


def test_publishing_is_not_configured_until_a_policy_is_installed(tmp_path):
    w = W3World(tmp_path / "w")
    w.boundary.publishing = None
    assert refused(w.publish("schedule", w.pargs("schedule")), "publishing_not_configured")


# ═══ links and campaigns ════════════════════════════════════════════════════════════════════════════════
def test_a_tracked_link_carries_the_publication_and_goes_into_the_text_the_person_approves(w):
    a = w.pargs("schedule")
    p = w.svc.propose("schedule", binding_id="b-pub", asset=a["asset"], channel_ref="ig1", text="Launch day! {link}", scheduled_for=a["scheduled_for"], link="https://example.invalid/launch?ref=x",
                      campaign="launch")
    assert p.state == "pending_approval" and parse_utm(p.link) == {"utm_source": "instagram", "utm_medium": "social", "utm_campaign": "launch", "utm_content": p.pub_id}
    assert "ref=x" in p.link and p.link in w.approvals.pending(T)[0]["payload"]["text"]
    assert p.pub_id == publication_id(p.key) and w.pubs.get(T, p.pub_id)["effect_id"] == p.effect_id
    with pytest.raises(ValueError):
        tag_link("javascript:alert(1)", utm_source="x")
    # utm values that are not on a link in the text are refused, so the approval shows the link that will be posted
    bad = dict(w.pargs("schedule", asset=w.asset("u2", PNG + b"9")), utm={"utm_source": "instagram", "utm_campaign": "ghost"})
    assert refused(w.publish("schedule", bad), "utm_not_in_text")


def test_the_gateway_sees_the_publishing_capabilities_as_consequential_and_idempotent(w):
    ms = {m.name: m for m in w.registry.all() if m.name.startswith("social.post.")}
    assert set(ms) == {"social.post.publish", "social.post.draft", "social.post.schedule"}
    for n in ("social.post.draft", "social.post.schedule"):
        m = ms[n]
        assert m.side_effecting and m.idempotent and m.approval_policy.value == "required" and m.provider == "outbound"
        assert "grant_id" not in m.input_schema["properties"] and m.input_schema["additionalProperties"] is False
        assert getattr(w.registry.handler(n), "__governed_boundary__", None) == id(w.boundary)


# ═══ a service that does not answer is not a refusal ════════════════════════════════════════════════════
def test_a_media_service_that_is_down_when_the_post_is_made_defers_it_without_spending_the_approval(tmp_path):
    from agentic_os.governed_writes.apps import NotApplied

    class Down(MemoryAssetSource):
        down = False

        def fetch(self, tenant, asset_id):
            if self.down:
                raise NotApplied("the media service could not be reached")
            return super().fetch(tenant, asset_id)
    src = Down()
    w = W3World(tmp_path / "w", assets=src)
    a = w.pargs("schedule")
    w.publish("schedule", a)
    w.approve(a)
    src.down = True
    r = w.publish("schedule", a)
    assert r.status is GatewayStatus.ERROR and r.error.startswith("asset_unreadable") and untouched(w)
    assert w.approvals.get(T, w.eid(a))["status"] == "approved" and w.row(a)["state"] == "pending"      # not claimed, not spent: nothing was decided
    assert [x["phase"] for x in w.approvals.audit_rows(T, w.eid(a))][-1] in ("deferred", "result")
    src.down = False
    assert w.publish("schedule", a).output["state"] == "sent" and len(posts(w)) == 1                    # the same approval makes the one post once the service answers


def test_a_media_service_that_is_down_when_the_post_is_proposed_is_an_error_to_ask_again_not_a_refusal_stored_under_the_key(tmp_path):
    from agentic_os.governed_writes.apps import NotApplied

    class Down(MemoryAssetSource):
        down = False

        def describe(self, tenant, asset_id):
            if self.down:
                raise NotApplied("the media service could not be reached")
            return super().describe(tenant, asset_id)
    src = Down()
    w = W3World(tmp_path / "w", assets=src)
    a = w.pargs("schedule")
    src.down = True
    r = w.publish("schedule", a)
    assert r.status is GatewayStatus.ERROR and r.error.startswith("asset_source_unavailable") and w.approvals.pending(T) == []
    src.down = False
    assert w.publish("schedule", a).status is GatewayStatus.PENDING_APPROVAL                         # the refusal was not stored: the same call now proposes


def test_a_file_with_no_export_target_is_not_a_postable_file(w):
    raw = w.asset("raw", PNG + b"r", target="not_a_platform")
    assert refused(w.publish("schedule", w.pargs("schedule", asset=raw)), "asset_not_exported")
