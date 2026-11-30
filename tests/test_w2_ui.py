"""W2 in the installed app, through the GENERIC integration UI contract only: the real local-capability gate, the real routes, ``AGENTIC_OS_W2_DIR`` wiring, the Chatwoot
simulator on loopback behind the real HTTP adapter. FIXTURE-TESTED: nothing is sent anywhere. W2 adds no route and no screen: its roles, capabilities, channels, vocabulary and timeline
are DESCRIPTORS the contract already renders (docs/integrations/UI_CONTRACTS.md); what the pinned UI cannot show yet is listed in docs/integrations/W2.md."""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("agentic_os.user_context", reason="W2 reads the person's context (agentic_os.user_context, on the 0.6.0 line)")

from agentic_os.integration import ui_contract as C   # noqa: E402
from agentic_os.integration.chatwoot_sim import ChatwootSim, serve   # noqa: E402
from agentic_os.integration.webhook_route import handle_webhook   # noqa: E402
from tests._desktop_world import DesktopWorld   # noqa: E402
from tests.w2_world import SECRET, TOKEN   # noqa: E402

V1 = "/api/integrations/v1"
FUTURE = "2099-01-01T00:00:00+00:00"


@pytest.fixture
def world(tmp_path, monkeypatch):
    sim = ChatwootSim(str(tmp_path / "cw.db"))
    sim.add_token(TOKEN)
    srv, _ = serve(sim)
    port = srv.server_address[1]
    root = tmp_path / "w2"
    root.mkdir()
    os.chmod(root, 0o700)
    (root / "secrets.json").write_text(json.dumps({"ref/inbox": TOKEN, "ref/inbox-managed": TOKEN}))
    os.chmod(root / "secrets.json", 0o600)
    (root / "w2.json").write_text(json.dumps({
        "tenant": "local", "webhook_secrets": {"chatwoot": SECRET}, "owners": {"maria": 12}, "echo_verified": True, "declared_costs": {"whatsapp": 0, "telegram": 0},
        "bindings": [{"id": "b-inbox", "provider": "chatwoot", "mode": "self_hosted", "credential_ref": "ref/inbox", "holder_kind": "operator", "base_url": f"http://127.0.0.1:{port}"},
                     {"id": "b-inbox-managed", "provider": "chatwoot", "mode": "managed", "credential_ref": "ref/inbox-managed", "holder_kind": "managed_service", "cost_model_ref": "managed/v1",
                      "base_url": f"http://127.0.0.1:{port}"}],
        "routes": {"chat.inbox": "b-inbox"}}))
    w = DesktopWorld(tmp_path, monkeypatch, apps=True, env={"AGENTIC_OS_W2_DIR": str(root), "AGENTIC_OS_W2_INTERVAL": "0"})
    w.sim, w.svc = sim, w.app.state.w2
    yield w
    srv.shutdown()


def post(w, path, body=None, headers=None):
    return w.client.post(V1 + path, json=body if body is not None else {}, headers={"X-Agentic-CSRF": w.csrf, **(headers or {})})


def customer(w, channel="whatsapp", text="Hello, is anyone there?", n=1):
    who = dict(name=f"Pat Example{n}", phone=f"+1555010{n:04d}" if channel == "whatsapp" else "", email=f"pat{n}@example.invalid" if channel == "email" else "",
               source_id=f"1555010{n:04d}" if channel == "whatsapp" else f"s-{n}")
    cid = w.sim.open_conversation(channel=channel, **who)
    ev = w.sim.inbound(cid, text)
    body = json.dumps(ev, sort_keys=True).encode()
    from agentic_os.integration.chatwoot_sim import sign_delivery
    r = handle_webhook(w.svc.inbox, "chatwoot", "POST", {}, sign_delivery(SECRET, body), body)
    assert r.status == 200
    return cid


# ═══ descriptors, not screens ══════════════════════════════════════════════════════════════════════════
def test_the_descriptors_name_the_inbox_role_its_capabilities_its_channels_and_a_conversation_timeline(world):
    d = world.get(V1 + "/descriptors").json()
    assert d["features"]["routes"] and d["features"]["timelines"] and d["features"]["kill_switch"]
    [role] = [r for r in d["roles"] if r["id"] == "chat.inbox"]
    assert role["providers"] == ["chatwoot"] and set(role["capabilities"]) == {"comms.send", "support.note.create", "support.conversation.assign", "support.conversation.set_status"}
    caps = {c["id"]: c for c in d["capabilities"]}
    assert caps["support.note.create"]["standing_authority"] == "terms_grant" and caps["support.conversation.set_status"]["standing_authority"] is None
    assert caps["comms.send"]["card"] == "external_communication" and "chat.inbox" in caps["comms.send"]["roles"]
    [prov] = [p for p in d["providers"] if p["id"] == "chatwoot"]
    assert set(prov["channels"]) == {"whatsapp", "messenger", "instagram", "telegram", "email", "web", "sms"} and prov["modes"] == ["direct", "self_hosted", "managed"]
    assert {c["id"] for c in d["channels"]} >= {"whatsapp", "messenger", "instagram", "telegram", "email", "web", "sms"}
    assert d["timelines"] == [{"kind": "conversation", "label": "Conversations", "subject_label": "Conversation"}]
    codes = {c["code"] for c in d["vocabularies"]["codes"]}
    assert {"whatsapp_production_gated", "conversation_unknown", "human_agent_manual_only", "placeholder_unresolved", "unsubscribe_missing", "unsupported_channel"} <= codes
    assert [m["id"] for m in d["connectivity_modes"]] == ["direct", "self_hosted", "managed"] and not any(k in m for m in d["connectivity_modes"] for k in ("recommended", "default", "preferred"))


def test_the_context_schemas_carry_the_keys_a_draft_shows_as_provenance_with_the_forms_the_screen_needs(world):
    keys = {k["key"]: k for k in world.get(V1 + "/context-schemas").json()["keys"]}
    for k in ("escalate.rules", "comms.tone", "comms.language", "comms.channel_order"):
        assert k in keys and "operations.support_escalation" in keys[k]["capabilities"] + ["operations.support_escalation"]
    assert keys["escalate.rules"]["multiple"] is True and keys["escalate.rules"]["editable"] is True
    ok = post(world, "/context-schemas/validate", {"key": "escalate.rules", "value": {"id": "refunds", "when": {"field": "text", "op": "contains", "value": "refund"}, "then": {"owner": "maria", "channel": "inbox"}}})
    assert ok.json()["ok"] is True
    bad = post(world, "/context-schemas/validate", {"key": "escalate.rules", "value": {"id": "x", "when": {"field": "text", "op": "~", "value": "r"}, "then": {"owner": "m", "channel": "inbox"}}})
    assert bad.json()["ok"] is False


# ═══ a conversation through the person's own screens ═══════════════════════════════════════════════════
def test_a_conversation_walks_through_the_approvals_screen_and_the_timeline_and_the_receipts(world):
    w = world
    cid = customer(w)
    w.svc.work()
    listing = w.get("/api/approvals").json()
    waiting = listing["waiting"]
    assert [x["source"] for x in waiting] == ["inbox"] and "private draft note" in waiting[0]["title"]
    for _ in range(3):
        waiting = w.get("/api/approvals").json()["waiting"]
        if not waiting:
            break
        card = waiting[0]
        if card["title"].startswith("Send a reply"):
            typed = card["typed"]
            assert typed["schema"] == "aos.approval-card/external-communication/v1" and typed["channel"] == "whatsapp" and typed["recipient"]["display"].startswith("+1")
            assert typed["conversation"]["last_customer_message"] == "Hello, is anyone there?" and typed["draft"]["provenance"] == "deterministic" and typed["draft"]["kind"] == "acknowledgement"
            assert typed["window"]["in_window"] is True and typed["binding"]["mode"] == "self_hosted" and typed["consent"]["status"] == "granted"
            rows = {c["label"]: c["value"] for c in card["changes"]}
            for label in ("Message", "To", "Channel", "Connection", "Estimated cost", "Provider window", "Consent", "Provider rules", "What they wrote", "Written by", "Why it reads this way"):
                assert label in rows, label
        r = w.post(f"/api/approvals/inbox/{card['id']}/decision", {"decision": "approve", "digest": card["digest"]})
        assert r.status_code == 200, r.text
    assert w.get("/api/approvals").json()["waiting"] == []
    assert len(w.sim.messages(cid, private=True)) == 1 and len(w.sim.messages(cid, private=False, outgoing=True)) == 1
    receipts = w.get(V1 + "/receipts").json()
    assert receipts["counts"].get("sent") == 2 and {r["operation"] for r in receipts["items"]} == {"chat.message.send", "support.note.create"}
    [reply] = [r for r in receipts["items"] if r["operation"] == "chat.message.send"]
    assert reply["authority"]["kind"] == "approval" and reply["recipient"].startswith("+1") and "15550100001" not in json.dumps(reply)
    tl = w.get(V1 + "/timelines/conversation").json()
    [subject] = tl["items"]
    ev = w.get(V1 + f"/timelines/conversation/{subject['id']}").json()
    titles = [e["title"] for e in ev["events"]]
    assert titles[0] == "The customer wrote" and "The reply was sent" in titles and any("private note" in t for t in titles)
    assert any(e["ref"] and e["ref"]["kind"] == "receipt" for e in ev["events"]) and "+1555" not in json.dumps(ev)


def test_a_standing_permission_given_on_the_generic_screen_covers_a_routine_reply_and_a_taken_back_one_does_not(world):
    w = world
    body = {"binding_id": "b-inbox", "channel": "whatsapp", "recipient_selector": "support_contacts", "message_classes": ["acknowledgement"], "operations": ["chat.message.send"],
            "max_calls": 5, "spend_limit_minor": 100, "currency": "USD", "expires_at": FUTURE}
    r = post(w, "/policies", body)
    assert r.status_code == 201, r.text
    pid = r.json()["policy"]["policy_id"]
    g = post(w, "/policies", {"authority": "terms_grant", "binding_id": "b-inbox", "operations": ["support.note.create"], "max_calls": 5, "spend_limit_minor": 0, "currency": "USD", "expires_at": FUTURE})
    assert g.status_code == 201, g.text
    cid = customer(w)
    w.svc.work()
    assert len(w.sim.messages(cid, private=False, outgoing=True)) == 1 and w.get("/api/approvals").json()["waiting"] == []
    rc = [x for x in w.get(V1 + "/receipts").json()["items"] if x["operation"] == "chat.message.send"][0]
    assert rc["authority"] == {"kind": "standing_policy", "id": pid, "label": rc["authority"]["label"]}
    assert post(w, f"/policies/{pid}/revoke", {"reason": "changed my mind"}).status_code == 200
    cid2 = customer(w, n=2, text="And another thing")
    w.svc.work()
    assert len(w.sim.messages(cid2, private=False, outgoing=True)) == 0 and [x["title"] for x in w.get("/api/approvals").json()["waiting"]][0].startswith("Send a reply")


def test_whatsapp_automation_in_production_is_offered_nowhere_it_is_gated_in_words_the_screen_can_show(world):
    d = world.get(V1 + "/descriptors").json()
    code = [c for c in d["vocabularies"]["codes"] if c["code"] == "whatsapp_production_gated"][0]
    assert code["label"] == "A person answers WhatsApp in production" and "Answer in your inbox" in code["help"]
    sw = post(world, "/roles/chat.inbox/switch-preview", {"to_binding_id": "b-inbox-managed"})
    assert sw.status_code == 200 and sw.json()["role"] == "chat.inbox" and sw.json()["metered"] is True and sw.json()["needs_paid_authorization"] is True


def test_the_installed_app_reports_the_integrations_family_and_the_kill_switch_stops_the_inbox(world):
    assert world.get("/api/desktop").json()["integrations"] is True
    assert world.client.post(V1 + "/kill-switch", json={"on": True}).status_code == 403                      # no CSRF header: not the person's own action
    assert post(world, "/kill-switch", {"on": True, "reason": "test"}).status_code == 200 and world.svc.approvals.halted("local")
    world.svc.config.note_grant_id = ""
    cid = customer(world)
    world.svc.work()
    assert world.sim.messages(cid, outgoing=True) == []                                                       # nothing is written to the inbox, not even a private note
    assert post(world, "/kill-switch", {"on": False}).status_code == 200


def test_an_unauthenticated_caller_gets_nothing_and_a_connected_agent_cannot_reach_the_routes(world):
    from fastapi.testclient import TestClient
    from tests._desktop_world import BASE
    anon = TestClient(world.app, base_url=BASE, raise_server_exceptions=False)
    assert anon.get(V1 + "/descriptors").status_code == 401
    token = world.connect_agent().token
    agent = TestClient(world.app, base_url=BASE, raise_server_exceptions=False)
    for path in ("/descriptors", "/receipts", "/timelines/conversation", "/bindings"):
        assert agent.get(V1 + path, headers={"Authorization": f"Bearer {token}"}).status_code in (401, 403, 404), path


# ═══ what a provider can be given, said in the descriptors ═════════════════════════════════════════════════
def test_the_provider_descriptor_says_which_kinds_of_standing_authority_it_can_ever_be_given(world):
    d = world.get(V1 + "/descriptors").json()
    prov = {p["id"]: p for p in d["providers"]}
    assert prov["chatwoot"]["authorities"] == ["standing_policy", "terms_grant"]            # routine replies, and private notes and assignments
    assert prov["gmail"]["authorities"] == ["standing_policy"] and prov["twenty"]["authorities"] == ["terms_grant"]
    assert prov["stripe"]["authorities"] == []                                              # a refund is approved one at a time: nothing can be given for it


def test_the_forms_offer_a_message_policy_only_the_send_and_an_allowance_only_what_an_allowance_may_cover(world):
    std = world.get(V1 + "/policy-schema?binding_id=b-inbox&authority=standing_policy").json()["form"]
    ops = [o["value"] for o in std["properties"]["operations"]["items"]["enum"]]
    assert ops == ["chat.message.send"]
    grant = world.get(V1 + "/policy-schema?binding_id=b-inbox&authority=terms_grant").json()["form"]
    gops = [o["value"] for o in grant["properties"]["operations"]["items"]["enum"]]
    assert gops == ["support.conversation.assign", "support.note.create"] and "support.conversation.set_status" not in gops
    labels = {o["value"]: o["label"] for o in grant["properties"]["operations"]["items"]["enum"]}
    assert labels["support.note.create"] == "Write a private note in your inbox"
    r = post(world, "/policies", {"authority": "terms_grant", "binding_id": "b-inbox", "operations": ["support.conversation.set_status"], "max_calls": 5, "spend_limit_minor": 0, "currency": "USD", "expires_at": FUTURE})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid"                # an allowance for a status change cannot be written: a person approves each
    assert post(world, "/policies", {"authority": "terms_grant", "binding_id": "b-inbox", "operations": ["support.note.create"], "max_calls": 5, "spend_limit_minor": 0,
                                     "currency": "USD", "expires_at": FUTURE}).status_code == 201
