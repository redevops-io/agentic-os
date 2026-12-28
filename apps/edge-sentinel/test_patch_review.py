import importlib

import pytest

review = importlib.import_module("edge-sentinel.patch_review")
memory = importlib.import_module("edge-sentinel.memory_eval")


def test_patch_gate():
    content = b"demo==1.0\n"
    proposal = review.propose(content, "demo", "1.0", "1.1")
    assert "+demo==1.1" in proposal["diff"]
    before = dict(state="done", coverage="complete", gap_reasons=[], findings_total=1,
                  findings=[{"rule_id": "R"}], artifact_sha256=proposal["base_sha256"],
                  engine_revision="a", database_revision="d", scope="test")
    after = dict(before, findings=[], findings_total=0, artifact_sha256=proposal["candidate_sha256"])
    tests = dict(artifact_sha256=after["artifact_sha256"], passed=True, tests_run=5)

    def assess(report, receipt=tests):
        return review.assess_patch(content, "demo", "1.0", "1.1", "R", before, report, receipt)["status"]

    assert assess(after) == "reported_rule_cleared_pending_review"
    for update in (dict(coverage="partial"), dict(gap_reasons=["timeout"]), dict(database_revision="new"),
                   dict(findings_total=3), dict(artifact_sha256="stale"), dict(state="running")):
        assert assess(dict(after, **update)) == "review_required"
    assert assess(after, dict(tests, passed=False)) == "review_required"
    with pytest.raises(ValueError):
        review.propose(content + b"Demo==2.0\n", "demo", "1.0", "1.1")


def test_memory_is_offline_and_reproducible():
    results = memory.benchmark()
    assert results == memory.benchmark()
    assert results["rules"] == results["fresh"]
    assert len({r["n"] for r in results.values()}) == 1


def test_memory_stress_control_cannot_use_rules():
    stress = memory.benchmark(retrieval_only=True)
    assert stress["fresh"]["abstention_rate"] == 1.0
    assert stress["rules"] == memory.benchmark()["rules"]


def test_model_can_only_select_a_supplied_forward_pin(monkeypatch):
    import json

    class Connection:
        status = 200
        choice = "1.1"

        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11234)

        def request(self, method, path, body, headers):
            assert "sensitive-name" not in body and "private" not in body

        def getresponse(self):
            return self

        def read(self, size):
            return json.dumps({"choices": [{"message": {"content": self.choice}}]})

        def close(self):
            pass

    monkeypatch.setattr("http.client.HTTPConnection", Connection)
    args = (b"# private\nsensitive-name==1.0\n", "sensitive-name", "1.0", ["1.1", "0.9"])
    result = review.local_proposal(*args)
    assert result["selected"] == "1.1" and "private" not in result["diff"]
    for choice in ("0.9", "3.0", "unknown"):
        Connection.choice = choice
        with pytest.raises(ValueError):
            review.local_proposal(*args)
