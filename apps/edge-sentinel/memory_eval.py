"""Offline leave-one-out benchmark of case retrieval on the frozen mapping corpus."""
import json
import random
import re

from .evaluation import ATTACK_CORPUS, NEGATIVE_CONTROLS, map_scenario_to_techniques, score


def tokens(name):
    return set(re.findall("[a-z0-9]+", name.lower().split("/")[-1]))


def benchmark(seed=42, *, retrieval_only=False):
    cases = [(e.input, e.expected) for e in ATTACK_CORPUS]
    cases.extend((e.input, ()) for e in NEGATIVE_CONTROLS if not e.authorized)
    results = {k: [] for k in ("rules", "fresh", "persistent", "shuffled")}
    rng = random.Random(seed)
    for name, truth in cases:
        query = tokens(name)
        memory = [(tokens(n), labels) for n, labels in cases if tokens(n) != query]
        rules = tuple(t for t, _ in map_scenario_to_techniques(name))
        for mode, pairs in results.items():
            predicted = () if retrieval_only and mode != "rules" else rules
            if mode in ("persistent", "shuffled"):
                labels = [y for _, y in memory]
                if mode == "shuffled":
                    rng.shuffle(labels)
                # One retrieval per query. Replace abstentions only, never override a rule.
                similarity, index = max(((len(query & t) / len(query | t), i)
                                         for i, (t, _) in enumerate(memory)), default=(0, -1))
                if not predicted and similarity >= 0.5:
                    predicted = labels[index]
            pairs.append((predicted, truth))
    return {k: {**score(pairs).to_dict(), "false_alerts": sum(bool(p) and not y for p, y in pairs)}
            for k, pairs in results.items()}


if __name__ == "__main__":
    print(json.dumps({"supplement": benchmark(), "retrieval_only": benchmark(retrieval_only=True)}, indent=2))
