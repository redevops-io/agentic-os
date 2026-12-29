"""Offline, non-promoting evaluation of Edge Sentinel evidence order and strategy transfer.

Use PYTHONPATH=.:apps with the pinned Context and Discovery runtimes. Only fixed
repository labels and reviewed repair descriptions are eligible model inputs.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import json
import random
import statistics
import time
from dataclasses import asdict
from pathlib import Path

from scripts.edge_sentinel_repair_trials import CASES, check, git, review, save

evaluation = importlib.import_module("edge-sentinel.evaluation")
lexical = importlib.import_module("edge-sentinel.memory_eval")
INITIAL = "3ad2043189ecca918a4a51a48f65801a684b9264"
CORPUS = "6bb6a2a73cc9f3893c8d1c5b8cb3f3e5a0f01a2b2916ee2a056e6fd8e9726780"
SEEDS = tuple(range(20))
ARMS = ("fresh", "persistent", "shuffled_labels")
BUDGET = 1024


def sha(data):
    return hashlib.sha256(data).hexdigest()


def labelled():
    rows = [(x.input, x.expected) for x in evaluation.ATTACK_CORPUS]
    rows.extend((x.input, ()) for x in evaluation.NEGATIVE_CONTROLS if not x.authorized)
    if sha(json.dumps(rows).encode()) != CORPUS:
        raise ValueError("unreviewed corpus revision")
    return dict(rows)  # one repeated abstention control


def historical():
    # Read the original labels without executing old code.
    tree = ast.parse(git("show", INITIAL + ":apps/edge-sentinel/evaluation.py"))
    return {ast.literal_eval(call.args[0]): ast.literal_eval(call.args[1]) for call in ast.walk(tree)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "LabelledExample"}


def summarize(values):
    """Seeded percentile interval over query means, never over repeated permutations as separate cases."""
    if not values:
        return None
    rng = random.Random(91)
    means = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(1000))
    return {"n": len(values), "mean": statistics.mean(values), "bootstrap95": [means[24], means[974]]}


def rank(name, order, stable=False):
    # Reproduce memory_eval's max(similarity, index) for nearest evidence.
    query = lexical.tokens(name)
    hits = []
    for index, key in enumerate(order):
        terms = lexical.tokens(key)
        if terms == query:
            continue
        sim = len(query & terms) / len(query | terms)
        if sim:
            hits.append((sim, sha(key.encode()) if stable else index, key))
    return [(key, sim) for sim, _, key in sorted(hits, reverse=True)[:3]]


def similarity(first, second):
    a, b = [key for key, _ in first], [key for key, _ in second]
    common = set(a) & set(b)
    jaccard = len(common) / len(set(a) | set(b)) if a or b else 1
    left, right = ([x for x in order if x in common] for order in (a, b))
    n = len(common)
    rho = None if n < 2 else 1 - 6 * sum((i - right.index(k)) ** 2 for i, k in enumerate(left)) / (n * (n*n - 1))
    return jaccard, rho


def order_audit(rows, stable=False):
    keys = list(rows)
    orders = [random.Random(seed).sample(keys, len(keys)) for seed in SEEDS]
    metrics = {}
    evidence = {}
    for key in keys:
        def prediction(hits):
            return rows[hits[0][0]] if hits and hits[0][1] >= 0.5 else ()

        first = rank(key, keys, stable)
        repeated = [rank(key, keys, stable) for _ in SEEDS]
        shuffled = [rank(key, order, stable) for order in orders]
        same = [int(prediction(run) != prediction(first)) for run in repeated]
        changed = [int(prediction(run) != prediction(first)) for run in shuffled]
        comparisons = [similarity(first, hits) for hits in shuffled]
        per_query = {
            "same_order_flip": same, "shuffled_flip": changed,
            "net_output_flip": [a - b for a, b in zip(changed, same)],
            "top1_id_flip": [int(first[:1] != run[:1]) for run in shuffled],
            "top3_jaccard": [j for j, _ in comparisons],
            "spearman_on_shared": [r for _, r in comparisons if r is not None],
            "exact_label_match": [int(prediction(first) == rows[key])],
        }
        for metric, values in per_query.items():
            if values:
                metrics.setdefault(metric, []).append(statistics.mean(values))
        evidence[key] = dict(original=first, shuffled=shuffled)
    return dict(query_metrics={k: summarize(v) for k, v in metrics.items()}, evidence=evidence,
                original_order=keys, orders=orders, chronology=None)


def strategy_records(history, task, model):
    """Use the existing scope and evidence types. Never write to a live lesson store."""
    from context_runtime.learning.scope import LearningScope
    from discovery_runtime import learn
    from runtime_contracts import DecisionEvidence, ReaderKind

    evaluation.assert_strategy_only(task)
    scope = LearningScope(model=model, prompt=sha(Path(__file__).read_bytes()), strategy="frozen-label-transfer/v1",
                          workload=task, corpus=sha(json.dumps(history).encode()), authz="repo-only/offline",
                          reward="exact-priority-selection/v1")
    key = scope.key(task)
    records = []
    for name, answer, ref in history:
        evidence = DecisionEvidence("archive", ReaderKind.RULE, name, source_ref=ref)
        records.append(learn.observe(key, task, answer, learn.Outcome.GOOD, evidence=(evidence,),
                                     origin=learn.Origin.DEMONSTRATION, runtime_version=ref))
    return key, records


def context(key, records, arm):
    if arm not in ARMS:
        raise ValueError("unknown arm")
    if arm == "fresh":
        return []
    eligible = [r for r in records if r.context_signature == key]
    labels = [r.action for r in eligible]
    if arm == "shuffled_labels":
        if len(set(labels)) < 2:
            return []
        mixed = random.Random(12).sample(labels, len(labels))
        labels = mixed if mixed != labels else labels[1:] + labels[:1]
    return [(r.evidence[0].value, label) for r, label in zip(eligible, labels)]


def select(prompt, count, alphabet):
    from agentic_os.app.llm import governed_text
    from agentic_os.app.llm_settings import load_llm_settings
    from agentic_os.governance.classification import DataClassification

    fixture = importlib.import_module("edge-sentinel.fixture_mode")
    start = time.monotonic()
    meta = dict(prompt_sha256=sha(prompt.encode()), characters=len(prompt), choices=None,
                tokens=None, cost=None, temperature=0, max_tokens=BUDGET)
    if fixture.enabled() or fixture.read_refusal("memory trial"):
        return dict(meta, status="demo_disabled")
    st = load_llm_settings()
    if ((st.base_url or "").rstrip("/") != "http://127.0.0.1:11234/v1" or
            "NemoChonk" not in (st.model or "")):
        return dict(meta, status="route_unavailable")
    response = governed_text(prompt, classifications=(DataClassification.SECRET,), max_tokens=BUDGET, temperature=0)
    answer = "".join((response or "").split())
    valid = len(answer) == count and set(answer) <= set(alphabet)
    return dict(meta, status="answered" if valid else "no_usable_answer",
                choices=answer if valid else None, seconds=time.monotonic() - start)


def score(labels, predictions):
    pairs = list(zip(labels, predictions, strict=True))
    valid = [(expected, got) for expected, got in pairs if got is not None]
    return dict(n=len(pairs), unavailable=len(pairs) - len(valid), correct=sum(a == b for a, b in valid),
                false_alerts=sum(a == "0" and b == "1" for a, b in valid),
                missed=sum(a == "1" and b == "0" for a, b in valid),
                answered_accuracy=summarize([int(a == b) for a, b in valid]))


def detection(rows, model, out):
    old = historical()
    history = [(name, str(int(bool(labels))), INITIAL) for name, labels in old.items()]
    key, records = strategy_records(history, "prioritize evidence", model)
    # Split by label introduction, excluding normalized duplicates. No authorization-dependent controls.
    queries = [name for name in rows if all(lexical.tokens(name) != lexical.tokens(k) for k in old)]
    queries = random.Random(57).sample(queries, len(queries))
    truth = [str(int(bool(rows[k]))) for k in queries]
    answers = {"rules": [str(int(bool(evaluation.map_scenario_to_techniques(k)))) for k in queries]}
    answers["frozen_lexical"] = []
    for query in queries:
        hits = rank(query, list(old))
        answers["frozen_lexical"].append(str(int(bool(hits and hits[0][1] >= 0.5 and old[hits[0][0]]))))
    results = dict(scope=key, history=[asdict(r) for r in records], queries=queries, truth=truth, calls=[])
    for arm in ARMS:
        answers[arm] = []
        examples = context(key, records, arm)
        for pos in range(0, len(queries), 8):
            batch = queries[pos:pos + 8]
            prompt = (f"Offline label routing. For each of {len(batch)} scenario names use 1 if it merits "
                      "an ATT&CK mapping in defensive triage and 0 for benign or unmappable. "
                      f"Return only {len(batch)} binary digits, in order. Previous labels: "
                      + json.dumps(examples) + "\nNames: " + json.dumps(batch))
            response = select(prompt, len(batch), "01") if model != "disabled" else dict(status="disabled")
            results["calls"].append(dict(arm=arm, offset=pos, **response))
            answers[arm].extend(response.get("choices") or [None] * len(batch))
            save(out / "detection.json", results)
    results.update(predictions=answers, scores={k: score(truth, v) for k, v in answers.items()})
    for other in ("fresh", "shuffled_labels", "rules"):
        delta = [int(a == y) - int(b == y) for a, b, y in zip(answers["persistent"], answers[other], truth)
                 if a is not None and b is not None]
        results[f"paired_vs_{other}"] = summarize(delta)
    return results


def remediation(model, out):
    # The published November changes predate the December code issue. There is
    # only one strictly later target with two distinct preceding mechanisms.
    historical_fixes = [("restrict-publish", "fcb5f42864d3b3c114a83a1ed7083c0a405787dc"),
                        ("remove-retired-metadata", "565bb993dce17c770f9e3c02ba330c89f97754bd")]
    history = []
    for repair, ref in historical_fixes:
        profile = review.REPAIRS[repair]
        past = git("show", ref + ":" + profile.path)
        directory = out / "history" / repair
        directory.mkdir(parents=True)
        report = check(repair, past, directory)
        if report["coverage"] != "complete" or report["failures"]:
            return {"status": "incomplete historical checks"}
        history.append((profile.rule, str(list(CASES).index(repair) + 1), ref))
    key, records = strategy_records(history, "prioritize repair checks", model)
    target = "isolate-settings"
    revision = CASES[target][0]
    spec = review.REPAIRS[target]
    source = git("show", revision + ":" + spec.path)
    directory = out / "heldout"
    directory.mkdir()
    old = check(target, source, directory)
    rows = []
    menu = [f"{i}. {k}: {r.impact}" for i, (k, r) in enumerate(review.REPAIRS.items(), 1)]
    for arm in ("rules", "frozen_lexical", *ARMS):
        if arm == "rules":
            response = dict(choices=str(list(CASES).index(target) + 1), status="deterministic")
        elif arm == "frozen_lexical":
            known = {name: answer for name, answer, _ in history}
            hits = rank(spec.rule, list(known))
            matched = hits and hits[0][1] >= 0.5
            response = dict(choices=known[hits[0][0]] if matched else None,
                            status="retrieved" if matched else "abstained_no_neighbor")
        else:
            prompt = (f"Select the repair for {spec.rule} in {spec.path}. Return only 1, 2, 3 or 0 to abstain. "
                      + json.dumps(menu) + "\nHistory: " + json.dumps(context(key, records, arm)))
            response = select(prompt, 1, "0123") if model != "disabled" else dict(status="disabled")
        result = dict(arm=arm, **response, verification=None)
        if response.get("choices") == str(list(CASES).index(target) + 1):
            data, plan = review.propose(target, source, revision=revision, source_digest=old["artifact_sha256"],
                                        evidence_ref=old["receipt"])
            path = directory / arm
            path.mkdir()
            new = check(target, data, path)
            result["verification"] = review.compare(plan, source, data, revision=revision,
                                                    read_evidence={r["build"]: r for r in (old, new)}.get)
            result["build"] = new["build"]
        elif response.get("choices") in ("1", "2"):
            result["verification"] = "incompatible_rejected"
        rows.append(result)
    return dict(scope=key, history=[asdict(r) for r in records], trials=rows, n=1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    model = "disabled"
    if args.model:
        from agentic_os.app.llm_settings import load_llm_settings
        model = Path(load_llm_settings().model or "unavailable").name
    corpus = labelled()
    report = dict(model=model, corpus=CORPUS, scope="public repository regression only",
                  source=git("rev-parse", "HEAD").decode().strip(), seeds=SEEDS,
                  controls=evaluation.assert_quality_gates()["controls"],
                  incumbent=evaluation.evaluate_attack_mapping().to_dict(),
                  incident_linkage="unavailable: no independently labelled operation pairs",
                  promotion=False)
    for label in ("existing", "stable_id"):
        audit = order_audit(corpus, stable=label == "stable_id")
        save(args.output / (label + ".json"), audit)
        report[label] = audit["query_metrics"]
    save(args.output / "summary.json", report)
    report["remediation"] = remediation(model, args.output)
    save(args.output / "summary.json", report)
    experiment = detection(corpus, model, args.output)
    save(args.output / "detection.json", experiment)
    report["scores"] = experiment["scores"]
    save(args.output / "summary.json", report)
