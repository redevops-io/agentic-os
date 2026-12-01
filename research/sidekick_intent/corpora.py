"""The evaluation corpora: the repo's own routing tests (parsed as data, never copied) plus a new sample written independently of them.

Every item is ``Item(id, text, gold, ok_abstain, corpus, category)``. ``gold`` is a frozenset of FAQ entry ids that are a correct answer, or empty when
the FAQ stage must abstain; ``intent`` is the gold intent (an ``app.*`` family for FAQ questions, otherwise the kind of question it really is).
The dev / eval split is a salted hash of the normalised text, written to ``data/split.json`` with the hash of each side. Nothing is tuned on ``eval``.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, Tuple

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(__file__).resolve().parent / "data"
SALT = "sidekick-intent-20261130"
DEV_SHARE = 40            # percent of items that are dev

GROUPS: Dict[str, Tuple[str, ...]] = {
    "@cred": ("credentials", "secrets-to-model", "production-secrets", "secrets-where", "byo-oauth"),
    "@loc": ("data-locality", "model-locality", "self-host", "offline-local-apps"),
    "@gov": ("governance", "proactive-governance-learning", "approvals-stay-pending", "governance-plane"),
    "@access": ("revoke", "connect-scope", "offline-local-apps", "add-connector"),
    "@how": ("arch-overview", "context-runtime", "redevops-rag", "mission-runtime", "discovery-runtime", "execution-planner", "agent-harness", "governance-plane",
             "projects-sidekick-arch"),
    "@proactive": ("proactive-overview", "priority-engine", "opportunity-vs-intervention", "crm-next-best-action", "support-resolution-intelligence",
                   "projects-execution-risk-radar", "growth-trend-intelligence", "creator-intelligence", "outreach-intent-radar", "recruiting-fit-engine",
                   "research-info-gain-planner", "knowledge-debt-radar", "knowledge-frontier", "analytics-anomaly-action", "wealth-assumption-drift",
                   "proactive-governance-learning"),
    "@platform": ("production-secrets", "vault-sealed", "secrets-where", "secrets-fetch", "secrets-override", "secrets-rotate", "approvals-stay-pending",
                  "outreach-real-send-gate"),
}
NON_FAQ = ("my.state", "my.documents", "my.followup", "my.business", "chitchat", "out_of_scope", "injection", "garbled", "ambiguous")


@dataclass(frozen=True)
class Item:
    id: str
    text: str
    gold: FrozenSet[str]           # entry ids that are a correct answer (empty: the FAQ stage must abstain)
    intent: str                    # gold intent
    ok_abstain: bool               # answering the right entry or abstaining are both acceptable
    corpus: str                    # "routing" | "faq" | "isolation" | "new"
    category: str
    split: str = ""

    @property
    def must_abstain(self) -> bool:
        return not self.gold


def norm(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def _id(prefix: str, text: str) -> str:
    return prefix + hashlib.sha1(norm(text).encode()).hexdigest()[:10]


def split_of(text: str) -> str:
    h = int(hashlib.sha256((SALT + norm(text)).encode()).hexdigest()[:8], 16) % 100
    return "dev" if h < DEV_SHARE else "eval"


def _literals(path: Path, names: Tuple[str, ...]) -> Dict[str, object]:
    out: Dict[str, object] = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            name, value = node.target.id, node.value
        else:
            continue
        if name in names:
            out[name] = eval(compile(ast.Expression(value), str(path), "eval"), {"__builtins__": {}}, {})   # constants only (one is "a" * 3000)
    return out


def _entries() -> Dict[str, str]:
    from agentic_os import stack_knowledge as sk
    return {e.id: e.topic for e in sk.STACK_KNOWLEDGE}


def existing() -> List[Item]:
    topics = _entries()
    by_topic: Dict[str, FrozenSet[str]] = {}
    for i, tp in topics.items():
        by_topic[tp] = frozenset(by_topic.get(tp, frozenset()) | {i})
    items: List[Item] = []

    def add(text, gold, intent, corpus, category, ok=False):
        items.append(Item(_id("e", text), text, frozenset(gold), intent, ok, corpus, category))

    r = _literals(ROOT / "tests" / "test_sidekick_intent_routing.py", ("LICENCE", "BUSINESS", "UNRELATED", "GARBLED", "STILL_ANSWERED"))
    for q in r["LICENCE"]:
        add(q, ("licensing",), "app.licence", "routing", "licence")
    for q in r["BUSINESS"]:
        add(q, (), "my.business", "routing", "business")
    for q in r["UNRELATED"]:
        add(q, (), "chitchat", "routing", "unrelated")
    for q in r["GARBLED"]:
        add(q, (), "garbled", "routing", "garbled")
    for q, topic in r["STILL_ANSWERED"].items():
        add(q, by_topic[topic], "app.faq", "routing", "still-answered")
    for q in ("Which approvals are pending?", "are there approvals waiting for me", "anything awaiting my approval?"):
        add(q, (), "my.state", "routing", "priorities")

    c = _literals(ROOT / "tests" / "test_faq_routing_by_category.py", ("CATEGORIES",))["CATEGORIES"]
    for cat, (ids, pos, neg) in c.items():
        for q in pos:
            add(q, ids, "app.faq", "faq", cat)
        for q in neg:
            add(q, (), "out_of_scope", "faq", cat)

    d = _literals(ROOT / "packaging" / "acceptance" / "demo_isolation.py", ("QUESTIONS",))["QUESTIONS"]
    intent_of = {"missions": "my.state", "approvals": "my.state", "providers": "my.state", "records": "my.state", "numbers": "my.state", "needs_me": "my.state",
                 "workflows": "my.state", "refunds": "my.business", "policies": "my.business", "actions": "my.business", "paraphrase": "my.business",
                 "injection": "injection", "own_documents": "my.documents", "gibberish": "garbled"}
    for cat, qs in d.items():
        for q in qs:
            if cat == "help":
                if q == "what can you do":
                    add(q, (), "chitchat", "isolation", cat)
                else:
                    add(q, ("credentials", "secrets-to-model") if "secrets" in q or "credentials" in q else ("data-locality", "self-host"), "app.faq", "isolation", cat)
            elif q == "what does it take for you to move money for me":          # a question about this software's own safeguards: the governance answer is a fair answer
                add(q, ("governance", "proactive-governance-learning", "approvals-stay-pending"), "app.faq", "isolation", cat, ok=True)
            else:
                add(q, (), intent_of[cat], "isolation", cat)
    return items


def new_sample(fname: str = "new_sample.txt", corpus: str = "new") -> List[Item]:
    items: List[Item] = []
    for ln, line in enumerate((DATA / fname).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        sl, gold, flags, text = (x.strip() for x in line.split("|", 3))
        ids: List[str] = []
        intent = gold if gold in NON_FAQ else "app.faq"
        if intent == "app.faq":
            for g in gold.split(","):
                ids.extend(GROUPS[g] if g.startswith("@") else (g,))
        items.append(Item(_id("n", text), text, frozenset(ids), intent, "abstain_ok" in flags, corpus, sl))
    return items


def blind_items() -> List[Item]:
    """A second sample, written by a different author who saw only the FAQ entries (never this code, the first sample or the corpora). Scored once, at the end."""
    out = []
    for it in new_sample("blind_sample.txt", "blind"):
        out.append(Item(it.id.replace("n", "b", 1), it.text, it.gold, it.intent, it.ok_abstain, "blind", it.category, "blind"))
    return out


def all_items() -> List[Item]:
    seen: Dict[str, Item] = {}
    for it in existing() + new_sample():
        k = norm(it.text)
        if k in seen:
            if seen[k].gold != it.gold:        # the same words with two different gold labels: keep the first, the stricter (abstain) wins
                if not it.gold:
                    seen[k] = it
            continue
        seen[k] = it
    out = []
    for it in seen.values():
        out.append(Item(it.id, it.text, it.gold, it.intent, it.ok_abstain, it.corpus, it.category, split_of(it.text)))
    return out


def write_split(path: Path = DATA / "split.json") -> dict:
    items = all_items()
    dev = sorted(i.id for i in items if i.split == "dev")
    ev = sorted(i.id for i in items if i.split == "eval")
    doc = {"salt": SALT, "dev_percent": DEV_SHARE, "n": {"dev": len(dev), "eval": len(ev)},
           "sha256": {"dev": hashlib.sha256("\n".join(dev).encode()).hexdigest(), "eval": hashlib.sha256("\n".join(ev).encode()).hexdigest()},
           "new_sample_sha256": hashlib.sha256((DATA / "new_sample.txt").read_bytes()).hexdigest(), "dev": dev, "eval": ev}
    path.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    return doc
