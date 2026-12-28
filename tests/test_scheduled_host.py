import hmac
import json

from fastapi.testclient import TestClient

from agentic_os.mission.followup import Contact, FollowUps
from agentic_os.mission.followup_host import ScheduledHost
from agentic_os.mission.service import build_mission_app
from agentic_os.mission.temporal import WaitQueue


def test_host(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTIC_OS_CONTROL_TOKEN", "admin-test")
    monkeypatch.setenv("AGENTIC_OS_TENANT_TOKENS", "t=tenant-test")
    auth = {"Authorization": "Bearer admin-test"}
    key = b"a" * 32
    sent = []

    def extract(raw):
        return {"tenant": "t", "action": raw.decode(), "not_before": "2000-01-01T00:00:00Z"}

    def client():
        queue = WaitQueue(tmp_path / "wait", extract)
        dispatch = FollowUps(queue, lambda c, r: c.recipient == "ok",
                             telephone=lambda dest, msg: sent.append(msg))
        host = ScheduledHost(
            dispatch, tenant="t", phone_id="phone", app_secret=key,
            select=lambda t, a: Contact(t, a, "telephone", "ok", a),
            replies=lambda *args: "stop" if args == ("t", "phone", "1", "out") else None)
        return TestClient(build_mission_app(followups=host))

    queue = WaitQueue(tmp_path / "wait", extract)
    queue.register(b"stop")
    queue.register(b"send")
    c = client()
    assert c.post("/scheduled/tick").status_code == 401
    assert c.post("/scheduled/tick", headers={"Authorization": "Bearer tenant-test"}).status_code == 403
    path = "/scheduled/whatsapp"

    def callback(sender="1", phone="phone", suffix=b"", headers=auth, kind="text"):
        msg = {"context": {"id": "out"}, "from": sender, "type": kind, "text": {"body": "reply"}}
        value = {"metadata": {"phone_number_id": phone}, "messages": [msg]}
        change = {"field": "messages", "value": value}
        raw = json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [change]}]}).encode()
        sig = "sha256=" + hmac.digest(key, raw, "sha256").hex()
        return c.post(path, headers={**headers, "X-Hub-Signature-256": sig}, content=raw + suffix)

    assert callback(headers={}).status_code == 401
    assert callback(suffix=b" ").status_code == 403
    assert callback(phone="foreign").status_code == 403
    assert callback(sender="other").json() == {"stopped": 0}
    assert callback(kind="audio").json() == {"stopped": 0}
    assert callback().json() == {"stopped": 1}
    assert callback().json() == {"stopped": 0}
    queue.register(b"also")
    # A different worker claims the first eligible action after the due snapshot.
    original = WaitQueue.due

    def race(self, tenant):
        due = original(self, tenant)
        if due:
            assert queue.claim(tenant, due[0])
        return due

    monkeypatch.setattr(WaitQueue, "due", race)
    assert client().post("/scheduled/tick", headers=auth).json() == {"attempts": 1}
    assert c.post("/scheduled/tick", headers=auth).json() == {"attempts": 0}
    assert sent == ["send"]
