"""Order and leakage controls for the offline Edge Sentinel audit. No model requests."""
from pathlib import Path

import pytest


@pytest.fixture
def trials(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "apps"))
    from scripts import edge_sentinel_memory_trials as experiment
    return experiment


def test_frozen_records_remain_intact_and_ungoverned_examples_stay_out(trials):
    rows = trials.labelled()
    assert len(rows) == 52
    assert not {x.input for x in trials.evaluation.NEGATIVE_CONTROLS if x.authorized}.intersection(rows)
    stable = trials.order_audit(rows, stable=True)
    assert len(stable["orders"]) == 20
    assert all(sorted(order) == sorted(rows) for order in stable["orders"])
    metrics = stable["query_metrics"]
    assert metrics["same_order_flip"]["mean"] == 0
    assert metrics["top3_jaccard"]["mean"] == 1
    assert metrics["top1_id_flip"]["mean"] == 0
    assert metrics["top3_jaccard"]["n"] == len(rows)
    assert stable["chronology"] is None
    assert rows == trials.labelled()


def test_order_ties_expose_different_references_without_claiming_label_drift(trials):
    rows = trials.labelled()
    audit = trials.order_audit(rows)
    assert audit["query_metrics"]["top1_id_flip"]["mean"] > 0
    assert audit["query_metrics"]["net_output_flip"]["mean"] == 0
    assert trials.similarity([], []) == (1.0, None)
    a = [("a", 1.0), ("b", 0.5)]
    assert trials.similarity(a, a[::-1]) == (1, -1)


def test_disabled_and_invalid_answers_have_no_credit(trials):
    report = trials.score("0011", ["1", None, "0", None])
    assert report["correct"] == 0 and report["unavailable"] == 2
    assert report["false_alerts"] == 1 and report["missed"] == 1
    assert report["answered_accuracy"]["n"] == 2
    assert trials.score("1", [None])["answered_accuracy"] is None


def test_scope_isolation_and_nontrivial_shuffle(trials):
    pytest.importorskip("context_runtime.learning.scope")
    history = [(key, str(int(bool(labels))), trials.CORPUS) for key, labels in trials.labelled().items()]
    key, records = trials.strategy_records(history, "prioritize evidence", "offline")
    changed, _ = trials.strategy_records(history, "prioritize evidence", "different-model")
    assert key != changed
    assert trials.context(changed, records, "persistent") == []
    assert trials.context(key, records, "fresh") == []
    real = trials.context(key, records, "persistent")
    mixed = trials.context(key, records, "shuffled_labels")
    assert real != mixed
    assert [name for name, _ in real] == [name for name, _ in mixed]
    assert sorted(label for _, label in real) == sorted(label for _, label in mixed)
    with pytest.raises(trials.evaluation.LearningScopeError):
        trials.strategy_records(history, "authorization", "offline")
