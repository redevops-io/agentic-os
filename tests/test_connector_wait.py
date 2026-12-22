from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from agentic_os import channels
from agentic_os.interaction.channels_whatsapp import WhatsAppChannelAdapter
from agentic_os.mission.followup import Contact, FollowUps, Telephone
from agentic_os.mission.temporal import WaitQueue
from agentic_os.world import connectors


@pytest.mark.parametrize("channel", ["email", "messenger", "telephone"])
def test_dispatch(tmp_path, monkeypatch, channel):
    start = now = datetime(2026, 12, 22, tzinfo=UTC)

    def queue():
        def extract(source):
            return {
                "tenant": "t",
                "action": "a",
                "not_before": (start + timedelta(days=int(source))).isoformat(),
            }

        return WaitQueue(tmp_path / "db", extract, clock=lambda: now)

    sent = []

    def mail(*a, **kw):
        sent.append(a[1])
        return {"MessageID": "m"}

    def chat(*a):
        sent.append(a[1])
        return 200, b'{"messages":[{"id":"m"}]}'

    def phone(url, data, **kw):
        assert "&lt;Hangup/&gt;" in data["Twiml"]
        sent.append(url)
        return 201, {"sid": "m"}

    monkeypatch.setattr(connectors, "_http", mail)
    monkeypatch.setattr(channels, "_http_json", phone)

    def factory(allowed=True):
        return FollowUps(
            queue(),
            lambda c, r: allowed,
            email=connectors.PostmarkConnector("fake"),
            messenger=WhatsAppChannelAdapter(
                phone_number_id="test", access_token="fake", transport=chat
            ),
            telephone=Telephone("AC" + "a" * 32, "fake", "+12025550101"),
        )

    def proposal(name):
        return Contact(
            "t",
            "a",
            name,
            "test@example.invalid" if name == "email" else "+12025550102",
            "Hello <Hangup/>",
            "check",
        )

    q = queue()
    q.register(b"5")
    now += timedelta(days=5)
    assert q.due("t") == ("a",)
    q.register(b"9")
    assert not q.supersede(b"5", b"3")
    assert q.supersede(b"9", b"7")
    for name in ("messenger", "telephone", "email"):
        with pytest.raises(PermissionError):
            factory().dispatch(proposal(name))
    assert not sent
    now += timedelta(days=2)
    with pytest.raises(PermissionError):
        factory(False).dispatch(proposal(channel))

    def worker(_):
        try:
            factory().dispatch(proposal(channel))
            return True
        except PermissionError:
            return False

    with ThreadPoolExecutor(6) as pool:
        assert sum(pool.map(worker, range(6))) == 1
    assert len(sent) == 1
    assert not queue().cancel("t", "a")
    assert not worker(1)


def test_delayed_callback(tmp_path):
    q = WaitQueue(
        tmp_path / "db",
        lambda _: {
            "tenant": "t",
            "action": "a",
            "not_before": "2026-12-22T00:00:00+00:00",
        },
        clock=lambda: datetime(2027, 1, 1, tzinfo=UTC),
    )
    q.register(b"one")
    assert q.cancel("t", "a")
    q.register(b"late")
    assert not q.claim("t", "a")


def test_callback_restart(tmp_path):
    from agentic_os.mission.followup import receive_callback

    def factory():
        return WaitQueue(
            tmp_path / "db",
            lambda x: {
                "tenant": "t",
                "action": "a",
                "not_before": f"2026-12-{int(x)}T00:00:00+00:00",
            },
            clock=lambda: datetime(2026, 12, 26, tzinfo=UTC),
        )

    factory().register(b"25")
    events = {
        b"extend": {
            "kind": "revised",
            "tenant": "t",
            "action": "a",
            "previous": b"25",
            "replacement": b"27",
        },
        b"answer": {"kind": "resolved", "tenant": "t", "action": "a"},
    }
    with pytest.raises(PermissionError):
        receive_callback(factory(), b"unknown", events.get)
    assert receive_callback(factory(), b"extend", events.get)
    assert not factory().claim("t", "a")
    assert receive_callback(factory(), b"answer", events.get)
    assert not receive_callback(factory(), b"extend", events.get)
    assert not factory().eligible("t", "a", [datetime(2027, 1, 1, tzinfo=UTC)])
