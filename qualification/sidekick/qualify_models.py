"""Sidekick model qualification against real endpoints.

For each endpoint, asks the paraphrased questions below at the window the endpoint reports and at small forced windows, and records which
help entries the model chose, whether a right entry was among them, whether a right entry was shown to it, the tokens and the time. A missing
key, an unreachable address and a refused key are recorded as such (the failure handling is part of what is qualified).

Never records or prints a key, a server's error text or the model's own words: only the identifiers it chose (curated entries).

    python -m qualification.sidekick.qualify_models --endpoint NAME=BASE_URL,MODEL[,KEY_ENV] [...] --windows 0,4096,2048 --out evidence.json
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from typing import Any, Dict, List, Set, Tuple

from agentic_os.sidekick_assistant import GroundedSidekick, OpenAICompatModel, _WINDOWS
from agentic_os.stack_knowledge import knowledge

#: (question, the entries that answer it). Paraphrased on purpose: none uses an entry's own wording. The last needs no help entry.
QUESTIONS: Tuple[Tuple[str, Set[str]], ...] = (
    ("I want Sidekick to use the LLM running on my own GPU box - where do I point it?", {"set-up-model", "model-locality", "self-host"}),
    ("Can the language model read my Stripe secret key?", {"secrets-to-model", "credentials"}),
    ("how do I hook up our HubSpot so the apps can use it", {"connect-app", "add-connector"}),
    ("I'd like Claude Code to talk to this, how?", {"connect-agent"}),
    ("after the cluster restarted nothing can read secrets and vault looks sealed", {"vault-sealed"}),
    ("Is any of my customer data used to train your AI?", {"third-party-sharing", "data-locality"}),
    ("how do I cut off an app I connected last week", {"revoke"}),
    ("what's the price and what licence is it under", {"licensing"}),
    ("can it do things on its own without me approving them", {"governance", "proactive-governance-learning", "governance-plane"}),
    ("I approved it but the action still shows as staged, why?", {"approvals-stay-pending"}),
    ("how do I replace a generated password with my own value", {"secrets-override"}),
    ("Do we need to worry about GDPR or HIPAA with this?", {"compliance"}),
    ("where do secrets live when this runs in production?", {"production-secrets", "secrets-where"}),
    ("Draft a two-sentence friendly follow-up note to a new lead who asked about our pricing.", set()),
)


def _endpoint(spec: str) -> Dict[str, str]:
    name, _, rest = spec.partition("=")
    parts = rest.split(",")
    if not name or len(parts) < 2:
        raise SystemExit(f"--endpoint wants NAME=BASE_URL,MODEL[,KEY_ENV], not {spec!r}")
    return {"name": name, "base": parts[0], "model": parts[1], "key_env": parts[2] if len(parts) > 2 else ""}


def qualify(ep: Dict[str, str], windows: List[int], timeout: float) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    key = os.environ.get(ep["key_env"], "") if ep["key_env"] else ""
    if ep["key_env"] and not key:
        return [{"endpoint": ep["name"], "status": "not_run", "reason": f"{ep['key_env']} is not set in this environment"}]
    for w in windows:
        for q, want in QUESTIONS:
            _WINDOWS.clear()
            m = OpenAICompatModel(ep["base"], ep["model"], api_key=key, timeout=timeout)
            t = time.monotonic()
            c = GroundedSidekick(model=m, context_window=w).consult(q)
            lc = dict(m.last_call or {})
            chose = list(c.answer.entry_ids) if c.answer else []
            shown = list(c.detail.get("shown") or [])
            rows.append({"endpoint": ep["name"], "model": ep["model"], "asked_window": w, "window": c.detail.get("window", w), "question": q,
                         "expected": sorted(want), "status": c.status, "reason": c.reason, "chose": chose,
                         "correct": bool(set(chose) & want) if want else c.status in ("no_match", "answered"),
                         "expected_shown": bool(set(shown) & want) if want else None, "shown": len(shown), "omitted": c.detail.get("omitted"),
                         "attempts": c.detail.get("attempts"), "http_status": c.detail.get("http_status"),
                         "prompt_tokens": lc.get("prompt_tokens"), "completion_tokens": lc.get("completion_tokens"), "finish": lc.get("finish"),
                         "calls": lc.get("calls"), "retried_without_thinking": bool(lc.get("retried_without_thinking")),
                         "seconds": round(time.monotonic() - t, 1)})
            if c.status == "failed" and c.reason in ("credentials", "model_not_found", "unreachable", "key_unavailable"):
                return rows                                    # the endpoint cannot answer at all: one row says why
    return rows


def summary(rows: List[Dict[str, Any]]) -> List[str]:
    out = ["| endpoint | window | correct | right entry shown | answered | failed (reason) | median s | max prompt tokens |", "|---|---|---|---|---|---|---|---|"]
    groups: Dict[Tuple[str, Any], List[Dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((r["endpoint"], r.get("window")), []).append(r)
    for (name, w), rs in groups.items():
        if rs[0].get("status") == "not_run":
            out.append(f"| {name} | - | not run: {rs[0]['reason']} | | | | | |")
            continue
        fails: Dict[str, int] = {}
        for r in rs:
            if r["status"] == "failed":
                fails[r["reason"]] = fails.get(r["reason"], 0) + 1
        shown = [r for r in rs if r["expected_shown"] is not None]
        secs = sorted(r["seconds"] for r in rs)
        out.append(f"| {name} | {w} | {sum(r['correct'] for r in rs)}/{len(rs)} | {sum(r['expected_shown'] for r in shown)}/{len(shown)} | "
                   f"{sum(r['status'] == 'answered' for r in rs)} | {', '.join(f'{k} {v}' for k, v in fails.items()) or '-'} | {secs[len(secs) // 2]} | "
                   f"{max((r['prompt_tokens'] or 0) for r in rs)} |")
    return out


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--endpoint", action="append", required=True)
    ap.add_argument("--windows", default="0,4096,2048", help="0: the window the endpoint reports (else 8192)")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    known = {e.id for e in knowledge()}
    assert all(want <= known for _, want in QUESTIONS), "a question expects an entry this build does not have"
    rows: List[Dict[str, Any]] = []
    for spec in a.endpoint:
        rows += qualify(_endpoint(spec), [int(x) for x in a.windows.split(",")], a.timeout)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump({"schema": "sidekick-model-qualification/1", "python": platform.python_version(), "rows": rows}, f, indent=1)
    print("\n".join(summary(rows)))
    # The evidence is written either way; the run fails when an endpoint gave no answer at all (not run, a refused key, a refused request), so a
    # qualification in which nothing answered is not reported as passed.
    silent = sorted({r["endpoint"] for r in rows} - {r["endpoint"] for r in rows if r.get("status") in ("answered", "no_match")})
    if silent:
        print(f"no answer at all from: {', '.join(silent)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
