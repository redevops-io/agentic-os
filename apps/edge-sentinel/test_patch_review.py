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
    from types import SimpleNamespace

    choice = "1.1"

    def rank(prompt, **kwargs):
        assert "sensitive-name" not in prompt and "private" not in prompt
        return choice

    monkeypatch.setattr("agentic_os.app.llm.governed_text", rank)
    monkeypatch.setattr("agentic_os.app.llm_settings.load_llm_settings",
                        lambda: SimpleNamespace(base_url="http://127.0.0.1:11234/v1"))
    args = (b"# private\nsensitive-name==1.0\n", "sensitive-name", "1.0", ["1.1", "0.9"])
    result = review.local_proposal(*args)
    assert result["selected"] == "1.1" and "private" not in result["diff"]
    for choice in ("0.9", "3.0", "unknown"):
        with pytest.raises(ValueError):
            review.local_proposal(*args)
    choice = "1.1"
    fixture = importlib.import_module("edge-sentinel.fixture_mode")
    monkeypatch.setattr(fixture, "_INSTALLED", True)
    with pytest.raises(ValueError):
        review.local_proposal(*args)


def test_pin_review_distinguishes_other_occurrences_of_a_rule():
    content = b"demo==1.0\n"
    plan = review.propose(content, "demo", "1.0", "1.1")
    target = {"rule_id": "R", "finding_id": "pkg:a"}
    other = {"rule_id": "R", "finding_id": "pkg:b"}
    before = dict(state="done", coverage="complete", gap_reasons=[], findings_total=2,
                  findings=[target, other], artifact_sha256=plan["base_sha256"],
                  engine_revision="a", database_revision="d", scope="test")
    sha = plan["candidate_sha256"]
    tests = dict(artifact_sha256=sha, passed=True, tests_run=3)

    def assess(rows):
        after = dict(before, artifact_sha256=sha, findings_total=len(rows), findings=rows)
        return review.assess_patch(content, "demo", "1.0", "1.1", target, before, after, tests)["status"]

    assert assess([other]) == "reported_finding_cleared_pending_review"
    assert assess([target]) == "review_required"
    assert assess([other, dict(other, finding_id="pkg:c")]) == "review_required"
    assert assess([other, other]) == "review_required"
    assert assess([{"rule_id": "R"}]) == "review_required"
