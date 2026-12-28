from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from agentic_os.mission.temporal import WaitQueue


def test_gate(tmp_path):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    now = start
    path = tmp_path / "queue"

    def factory():
        return WaitQueue(
            path,
            lambda b: {
                "tenant": "t",
                "action": "a",
                "not_before": (start + timedelta(days=int(b))).isoformat(),
            },
            clock=lambda: now,
        )

    q = factory()
    assert not q.claim("t", "a")
    q.register(b"3")
    q.register(b"5")
    q.register(b"1")
    now = start + timedelta(days=5) - timedelta(microseconds=1)
    assert not factory().claim("t", "a")
    assert not q.due("t")
    assert q.eligible("t", "a", [now, now + timedelta(seconds=1)]) == (
        now + timedelta(seconds=1),
    )
    with pytest.raises(ValueError):
        q.eligible("t", "a", [datetime(2026, 2, 1)])
    now += timedelta(microseconds=1)
    assert factory().due("t") == ("a",)
    assert not q.claim("other", "a")
    with ThreadPoolExecutor(6) as pool:
        assert sum(pool.map(lambda _: factory().claim("t", "a"), range(6))) == 1
    factory().register(b"5")
    assert not factory().claim("t", "a")
