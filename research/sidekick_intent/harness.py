"""Run the arms over the corpora, by split, and write the numbers.

    python -m research.sidekick_intent.harness --arms A,B --splits dev                       # development: never touches eval or blind
    python -m research.sidekick_intent.harness --arms A,B,C1,C2,D --splits dev,eval,blind --endpoint http://HOST:PORT --model NAME --out DIR

Arms: A lexical (the product today), B intent+slot deterministic, C1 B + local-model arbiter on soft abstentions only, C2 B + arbiter on every non-vetoed abstention,
D lexical + a model that may take an answer back. A model arm is skipped (and says so) when the endpoint is not given or not reachable.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Dict

from research.sidekick_intent import corpora
from research.sidekick_intent.metrics import by, latency_us, summarize


def run_arm(arm, items, repeat: int = 1):
    pairs, lat = [], []
    for it in items:
        best = None
        d = None
        for r in range(repeat):
            t0 = time.perf_counter()
            d = arm.decide(it.text)
            dt = (time.perf_counter() - t0) * 1e6
            best = dt if best is None else min(best, dt)
        lat.append(best)
        pairs.append((it, d))
    return pairs, lat


def evaluate(arm, items, splits=("dev", "eval"), repeat: int = 1) -> Dict[str, object]:
    out: Dict[str, object] = {"arm": arm.name}
    for sp in splits:
        sel = [i for i in items if i.split == sp]
        pairs, lat = run_arm(arm, sel, repeat)
        out[sp] = {"all": summarize(pairs), "new_only": summarize([p for p in pairs if p[0].corpus == "new"]),
                   "existing_only": summarize([p for p in pairs if p[0].corpus not in ("new", "blind")]),
                   "by_intent": by(pairs, lambda i: i.intent), "by_corpus": by(pairs, lambda i: i.corpus),
                   "by_slice": by([p for p in pairs if p[0].corpus in ("new", "blind")], lambda i: re.split(r"[-_]", i.category)[0] + ("-" + i.category.split("-")[1] if i.category.startswith(("lang", "miss")) and "-" in i.category else "")),
                   "reasons": _reasons(pairs), "latency_us": latency_us(lat)}
        out[sp]["_pairs"] = pairs
    return out


def _reasons(pairs):
    r: Dict[str, int] = {}
    for it, d in pairs:
        if not d.answered:
            r[d.reason] = r.get(d.reason, 0) + 1
    return dict(sorted(r.items(), key=lambda kv: -kv[1]))


def code_size(path, start: str = "", stop: str = "") -> int:
    """Code lines of a file (or of the part between two marker lines): not blank, not a comment, not inside a docstring. A rough size, not a complexity measure."""
    import ast
    src = Path(path).read_text(encoding="utf-8")
    lines = src.splitlines()
    skip = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body and isinstance(node.body[0], ast.Expr) \
                and isinstance(getattr(node.body[0], "value", None), ast.Constant) and isinstance(node.body[0].value.value, str):
            skip.update(range(node.body[0].lineno, node.body[0].end_lineno + 1))
    lo = next((n for n, ln in enumerate(lines, 1) if start and start in ln), 1)
    hi = next((n for n, ln in enumerate(lines, 1) if stop and stop in ln and n > lo), len(lines) + 1)
    return sum(1 for n in range(lo, hi) if n not in skip and lines[n - 1].strip() and not lines[n - 1].strip().startswith("#"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arms", default="A,B")
    ap.add_argument("--splits", default="dev")
    ap.add_argument("--endpoint", default="")
    ap.add_argument("--model", default="Qwen3.6-35B-A3B")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--out", default="")
    a = ap.parse_args(argv)
    items = corpora.all_items() + corpora.blind_items()
    from research.sidekick_intent import arms as M, arbiter
    from research.sidekick_intent.classifier import IntentClassifier
    client = None
    if a.endpoint:
        client = arbiter.ChatClient(a.endpoint, a.model)
        if not client.reachable():
            print(f"endpoint {a.endpoint} is not reachable: the model arms are skipped", file=sys.stderr)
            client = None
    splits = tuple(a.splits.split(","))
    res: Dict[str, object] = {}
    base = IntentClassifier()
    for k in a.arms.split(","):
        if k in ("C1", "C2", "C1b", "D") and client is None:
            res[k] = {"skipped": "no reachable endpoint"}
            continue
        arm = {"A": M.LexicalArm, "B": lambda: M.IntentArm(), "B2": lambda: M.IntentArm(True, "B2 intent+slot, strict spelling (post-hoc)"),
               "C1b": lambda: arbiter.ArbiterArm(IntentClassifier(strict_spelling=True), client, "soft", "C1b B2 + arbiter (soft, post-hoc)"), "C1": lambda: arbiter.ArbiterArm(base, client, "soft"), "C2": lambda: arbiter.ArbiterArm(base, client, "all"),
               "D": lambda: M.VetoArm(client)}[k]()
        t0 = time.time()
        r = evaluate(arm, items, splits, repeat=1 if k in ("C1", "C2", "C1b", "D") else a.repeat)
        r["wall_s"] = time.time() - t0
        if hasattr(arm, "called"):
            r["model_calls"], r["model_ms_mean"] = arm.called, (sum(arm.lat_ms) / len(arm.lat_ms) if arm.lat_ms else 0)
        if a.out:
            out = Path(a.out)
            out.mkdir(parents=True, exist_ok=True)
            with open(out / f"decisions_{k}.jsonl", "w") as f:
                for sp in splits:
                    for it, d in r[sp]["_pairs"]:
                        f.write(json.dumps({"split": sp, "id": it.id, "q": it.text, "intent": it.intent, "gold": sorted(it.gold), "ok_abstain": it.ok_abstain, "answer": d.entry_id,
                                            "reason": d.reason, "conf": round(d.confidence, 3), "via": d.via, "soft": d.soft}, ensure_ascii=False) + "\n")
        for sp in splits:
            r[sp].pop("_pairs")
        res[k] = r
    if client is not None:
        res["_model"] = {"endpoint_calls": client.calls, "prompt_tokens": client.prompt_tokens, "completion_tokens": client.completion_tokens, "model": a.model}
    here = Path(__file__).resolve().parent
    sk = here.parents[1] / "agentic_os" / "stack_knowledge.py"
    res["_code_size"] = {"A_matcher_code": code_size(sk, start="_SHORT_WORD ="), "A_entries_data": code_size(sk, stop="def help_questions"),
                         "B_code": code_size(here / "classifier.py") + code_size(here / "lexicon.py"), "B_declarative_spec": code_size(here / "spec.py"),
                         "arbiter_code": code_size(here / "arbiter.py")}
    if a.out:
        (Path(a.out) / "results.json").write_text(json.dumps(res, indent=1, ensure_ascii=False))
    for k, r in res.items():
        if k.startswith("_") or "skipped" in r:
            print(k, r)
            continue
        for sp in splits:
            s = r[sp]["all"]
            print(k, sp, {x: (round(v, 3) if isinstance(v, float) else v) for x, v in s.items() if x in ("n", "answered_a_must_abstain", "near_miss_wrong_rate", "near_miss_wrong_upper95", "wrong_entry_on_answerable", "false_abstention_rate", "correct_rate",
                                                                                                         "abstention_correct_unrelated", "injection_answered")}, {x: round(v, 1) for x, v in r[sp]["latency_us"].items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
