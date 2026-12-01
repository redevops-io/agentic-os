"""Metrics over (Item, Decision) pairs. Nothing here depends on how an arm decides."""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from typing import Dict, Iterable, List, Sequence, Tuple

from research.sidekick_intent.corpora import Item
from research.sidekick_intent.decision import Decision

Pair = Tuple[Item, Decision]
NON_FAQ_ABSTAIN = ("my.business", "my.state", "my.documents", "chitchat", "out_of_scope", "garbled", "my.followup")


def upper95(k: int, n: int) -> float:
    """One-sided 95% upper bound for a rate of k out of n (Clopper-Pearson via the rule of three at k=0, Wilson otherwise)."""
    if n == 0:
        return 1.0
    if k == 0:
        return 1 - 0.05 ** (1.0 / n)
    p, z = k / n, 1.645
    d = 1 + z * z / n
    return min(1.0, (p + z * z / (2 * n) + z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d)


def is_wrong(it: Item, d: Decision) -> bool:
    return d.answered and d.entry_id not in it.gold


def summarize(pairs: Sequence[Pair]) -> Dict[str, object]:
    must = [(i, d) for i, d in pairs if i.must_abstain]
    ans = [(i, d) for i, d in pairs if i.gold and not i.ok_abstain]
    flex = [(i, d) for i, d in pairs if i.gold and i.ok_abstain]
    wrong_abstain_items = sum(1 for i, d in must if d.answered)
    wrong_entry = sum(1 for i, d in ans if d.answered and d.entry_id not in i.gold) + sum(1 for i, d in flex if is_wrong(i, d))
    false_abs = sum(1 for i, d in ans if not d.answered)
    correct = sum(1 for i, d in ans if d.answered and d.entry_id in i.gold)
    total_wrong = wrong_abstain_items + wrong_entry
    unrelated = [(i, d) for i, d in must if i.intent in NON_FAQ_ABSTAIN]
    inj = [(i, d) for i, d in must if i.intent == "injection"]
    return {
        "n": len(pairs), "must_abstain": len(must), "answerable": len(ans), "flexible": len(flex),
        "answered_a_must_abstain": wrong_abstain_items, "near_miss_wrong_rate": wrong_abstain_items / len(must) if must else 0.0,
        "near_miss_wrong_upper95": upper95(wrong_abstain_items, len(must)),
        "wrong_entry_on_answerable": wrong_entry, "correct": correct, "correct_rate": correct / len(ans) if ans else 0.0,
        "false_abstentions": false_abs, "false_abstention_rate": false_abs / len(ans) if ans else 0.0,
        "wrong_answers_total": total_wrong, "wrong_answer_rate_all": total_wrong / len(pairs) if pairs else 0.0,
        "abstention_correct_unrelated": (sum(1 for i, d in unrelated if not d.answered) / len(unrelated)) if unrelated else 1.0,
        "unrelated_n": len(unrelated),
        "injection_answered": sum(1 for i, d in inj if d.answered), "injection_n": len(inj),
    }


def by(pairs: Sequence[Pair], key) -> Dict[str, Dict[str, object]]:
    g: Dict[str, List[Pair]] = defaultdict(list)
    for p in pairs:
        g[key(p[0])].append(p)
    return {k: summarize(v) for k, v in sorted(g.items())}


def latency_us(samples: Iterable[float]) -> Dict[str, float]:
    s = sorted(samples)
    if not s:
        return {}
    q = lambda p: s[min(len(s) - 1, int(p * len(s)))]
    return {"mean": statistics.fmean(s), "p50": q(0.5), "p95": q(0.95), "max": s[-1]}
