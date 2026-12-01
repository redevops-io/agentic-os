"""A deployment with no pending reader says "I cannot tell here", never "nothing needs you".

The installed app has the reader. A hosted or other non-desktop deployment running the live provider does not (yet): its surfaces used to answer
"Nothing needs you right now." because nothing had been asked. They now answer through the same contract, ``unsupported``, and say so. The hosted
demo's own provider (the sample one) is not changed: its scripted behaviour is the demo's.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from agentic_os.projects_api import LiveProjectionProvider, SampleProjectionProvider, create_app

HERE = "I cannot tell here (no pending reader for this deployment)"


def client(provider):
    return TestClient(create_app(provider), raise_server_exceptions=False)


def test_a_non_desktop_live_provider_cannot_tell_on_every_surface(monkeypatch):
    for k in ("AGENTIC_OS_CONTROL_TOKEN", "AGENTIC_OS_TENANT_TOKENS", "APPROVAL_SECRET"):
        monkeypatch.delenv(k, raising=False)
    c = client(LiveProjectionProvider())
    prio = c.get("/api/projects/main/priorities").json()
    assert prio["summary"] == HERE + "." and prio["surfaced"] == [] and prio["pending"]["state"] == "unsupported" and prio["pending"]["authoritative"] is False
    feed = c.get("/api/projects/main/today").json()
    assert feed["headline"] == HERE + "." and feed["counts"]["needs_action"] == 0
    note = c.get("/api/projects/main/today/notifications").json()
    assert note["summary"] == HERE and note["count"] == 0
    att = c.get("/api/projects/main/attention").json()
    assert [a["kind"] for a in att] == ["unavailable"] and att[0]["title"] == HERE
    said = c.post("/api/sidekick", json={"ctx": {"project": "main"}, "text": "what needs me today?"}).json()
    assert said["text"] == HERE + "." and "Nothing needs you" not in said["text"]


def test_the_hosted_demos_own_provider_is_unchanged():
    p = SampleProjectionProvider()
    prio = p.priorities("customer-ops")
    assert prio["basis"] == "sample" and "pending" not in prio and prio["surfaced"]
    c = client(p)
    assert "pending" not in c.get("/api/projects/customer-ops/priorities").json()
    assert c.get("/api/projects/customer-ops/today").json()["headline"].endswith("need your decision.")
    said = c.post("/api/sidekick", json={"ctx": {"project": "customer-ops"}, "text": "what needs me today?"}).json()
    assert "cannot tell" not in said["text"] and said["items"]


def test_a_provider_with_no_priorities_at_all_says_unsupported_too():
    class Bare(SampleProjectionProvider):
        priorities = None                                                # a provider that has no such surface
    c = client(Bare())
    prio = c.get("/api/projects/customer-ops/priorities").json()
    assert prio["summary"] == HERE + "." and prio["pending"]["state"] == "unsupported"
