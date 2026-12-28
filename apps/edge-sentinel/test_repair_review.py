"""Small adverse controls for the evaluator. Real historical runs use the offline runner."""
import importlib
from types import SimpleNamespace

import pytest

review = importlib.import_module("edge-sentinel.repair_review")
SOURCE = b'name: release\nappVersion: "0.3.1"\n'
REVISION = "a" * 40
RECIPE = "remove-retired-metadata"


def proposal(source=SOURCE, assisted=False):
    return review.propose(RECIPE, source, revision=REVISION, source_digest=review.digest(SOURCE),
                          evidence_ref="base-junit", use_model=assisted)


def comparison(before=None, after=None, *, change_plan=None, candidate=None, source=SOURCE):
    data, plan = proposal()
    spec = review.REPAIRS[RECIPE]
    common = dict(engine="pytest", database="suite", check=spec.check, source_tree="tree",
                  tests=["chart"], gaps=[], errors=[], coverage="complete", revision=REVISION, scope=spec.path)

    def evidence(content, receipt, **fields):
        return dict(common, build=review.build_id(REVISION, spec.path, content),
                    artifact_sha256=review.digest(content), receipt=receipt, **fields)

    old = evidence(SOURCE, "base-junit", failures=["chart"], findings=[plan["finding"]])
    new = evidence(data, "candidate-junit", failures=[], findings=[])
    reports = {old["build"]: dict(old, **(before or {})), new["build"]: dict(new, **(after or {}))}
    return review.compare(dict(plan, **(change_plan or {})), source, data if candidate is None else candidate,
                          revision=REVISION, read_evidence=reports.get)


def test_scoped_identity_and_reproduced_finding_required():
    _, plan = proposal()
    same_rule_elsewhere = plan["finding"][:2] + ["other-subject"]
    assert comparison() == "cleared_in_test_scope"
    assert comparison(dict(findings=[same_rule_elsewhere])) == "not_reproduced"
    assert comparison(dict(findings=[same_rule_elsewhere, plan["finding"]]),
                      dict(findings=[same_rule_elsewhere])) == "cleared_in_test_scope"
    assert comparison(after=dict(findings=[same_rule_elsewhere])) == "regression"
    assert comparison(after=dict(findings=[plan["finding"]])) == "still_present"


@pytest.mark.parametrize("change,reason", [
    (dict(revision="b" * 40), "wrong_revision"), (dict(build="different"), "wrong_revision"),
    (dict(artifact_sha256="bad"), "wrong_scope"), (dict(scope="different"), "wrong_scope"),
    (dict(check="other"), "wrong_scope"), (dict(tests=[]), "tests_unavailable"),
    (dict(errors=["collection"]), "tests_unavailable"), (dict(failures=["new failure"]), "regression"),
    (dict(gaps=["scanner incomplete"]), "incomplete"), (dict(coverage="partial"), "incomplete"),
    (dict(database="other"), "incomparable"), (dict(engine="other"), "incomparable"),
    (dict(source_tree="different"), "incomparable"), (dict(findings=None), "incomplete"),
])
def test_bad_receipts_never_clear(change, reason):
    assert comparison(after=change) == reason


def test_tamper_stale_source_or_irrelevant_change():
    assert comparison(source=SOURCE + b"#changed") == "source_or_candidate_changed"
    assert comparison(candidate=SOURCE + b"#untouched issue") == "source_or_candidate_changed"
    assert comparison(change_plan={"diff": "tampered"}) == "source_or_candidate_changed"
    assert comparison(change_plan={"evidence_ref": "another"}) == "wrong_base_evidence"
    with pytest.raises(ValueError):
        proposal(SOURCE + b"changed")
    with pytest.raises(ValueError):
        review.propose(RECIPE, SOURCE * 2, revision=REVISION, source_digest=review.digest(SOURCE * 2),
                       evidence_ref="base-junit")


@pytest.mark.parametrize("reply,status", [
    ("ABSTAIN", "abstained"), (None, "no_result"), ("run external command", "rejected"),
    ("1", "selected"),
    ("2", "rejected"),
])
def test_model_only_selects_the_approved_pair(monkeypatch, reply, status):
    monkeypatch.setattr("agentic_os.app.llm_settings.load_llm_settings",
                        lambda: SimpleNamespace(base_url="http://127.0.0.1:11234/v1"))

    def rank(prompt, **kwargs):
        assert "base-junit" not in prompt and "name: release" not in prompt
        return reply

    monkeypatch.setattr("agentic_os.app.llm.governed_text", rank)
    data, plan = proposal(assisted=True)
    assert data == proposal()[0]
    assert plan["model"] == status and plan["status"] == "proposed"
    assert (plan["selector"] == "model") == (status == "selected")


def test_fixture_or_nonlocal_has_no_model_call(monkeypatch):
    monkeypatch.setattr("agentic_os.app.llm.governed_text", lambda *a, **kw: pytest.fail("unexpected model"))
    monkeypatch.setattr("agentic_os.app.llm_settings.load_llm_settings",
                        lambda: SimpleNamespace(base_url="https://example.invalid"))
    assert proposal(assisted=True)[1]["model"] == "unavailable"
    monkeypatch.setattr(importlib.import_module("edge-sentinel.fixture_mode"), "_INSTALLED", True)
    assert proposal(assisted=True)[1]["model"] == "disabled"
