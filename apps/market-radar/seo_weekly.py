"""The weekly Market Intelligence run over the registered own sites, and the 30/60/90-day comparisons.

For every domain in ``own_sites.yaml``: the technical audit (``seo_audit``), the loop's ranked recommendations (``loop.recommend``),
query relevance and content gaps (``seo_measure``), the AI-search citation review queue, visibility readings, a snapshot of the
baseline metrics, the comparison with the baseline, and (when enabled) one draft pull request with the recommendations on the
site's repository (``seo_prs``).

    python scripts/market_intelligence_weekly.py validate
    python scripts/market_intelligence_weekly.py run --out DIR [--domain D] [--prs plan|dry-run|open] [--owner-inputs F]
                                                     [--citation-reviews F] [--baseline-dir DIR] [--clone-from-dir DIR]
    python scripts/market_intelligence_weekly.py compare --baseline FILE --current FILE

A metric that was not measured is ``UNKNOWN`` in the snapshot and in every comparison that touches it: a change is computed only
between two measured values.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
import urllib.robotparser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from . import loop, seo_audit, seo_measure, seo_prs, seo_registry

UNKNOWN = seo_registry.UNKNOWN
SNAPSHOT_SCHEMA = "mi-seo-snapshot/1"
MILESTONES = (30, 60, 90)
MILESTONE_WINDOW = 7          # a comparison within this many days of day 30/60/90 counts as that milestone
_BLOCK = re.compile(r"```mi-baseline\s*\n(.*?)\n```", re.S)
SECURITY_CODES = ("PRIVATE_EXPOSED",)   # never written to a public output: the draft pull request on the (private) site repository has them


def redact(snapshot: dict) -> dict:
    """The snapshot as it may be published: security findings keep their count and lose their address and detail."""
    s = json.loads(json.dumps(snapshot, default=str))
    t = s.get("technical") or {}
    for f in t.get("findings", []):
        if f.get("code") in SECURITY_CODES:
            f.update({"id": f"{f['code']}:redacted", "page": "redacted", "detail": "redacted in public output", "check": {"kind": "redacted"}})
    for it in (s.get("recommendations") or {}).get("items", []):
        if it.get("id", "").replace("REC-", "") in SECURITY_CODES:
            it.update({"pages": [], "evidence_refs": ["redacted"], "checks": [{"kind": "redacted"}]})
    return s


def _measured(value: Any, date: str, source: str) -> dict:
    return {"value": value, "measured_on": date, "source": source}


def technical_metrics(audit_result: dict, date: str) -> Dict[str, Any]:
    """The baseline metrics the technical audit measures. A site that could not be read gives UNKNOWN, never 0."""
    out: Dict[str, Any] = {k: UNKNOWN for k in ("pages_in_sitemap", "pages_indexable", "technical_findings", "structured_data_errors",
                                                 "broken_internal_links", "search_crawlers_blocked")}
    if audit_result.get("status") != "done":
        return out
    a = audit_result["site_audit"]
    src = "market-intelligence technical audit"
    sitemap_errors = [u for u in a.get("transport_errors", {}) if "sitemap" in u or u.endswith("/robots.txt")]
    if not sitemap_errors:
        out["pages_in_sitemap"] = _measured(a["pages_in_sitemap"], date, src)
    if not a.get("truncated"):
        out["pages_indexable"] = _measured(a.get("pages_indexable", 0), date, src)
        out["technical_findings"] = _measured(len(a["findings"]), date, src)
        out["structured_data_errors"] = _measured(sum(1 for v in a.get("structured_data", {}).values() if v["errors"]), date, src + " (pages with errors)")
        out["broken_internal_links"] = _measured(len({t for f in a["findings"] if f["code"] == "BROKEN_LINK" for t in f["check"].get("targets", [])}), date, src)
    if a.get("crawler_access", {}).get("robots_status") not in (0, None) and a["crawler_access"]["robots_status"] < 500:
        out["search_crawlers_blocked"] = _measured(sum(1 for r in a["crawler_access"]["search"].values() if r["robots"] == "disallowed"), date,
                                                   src + " (robots.txt)")
    return out


def _robots_allow(fetch, url: str) -> bool:
    st, body, _ = fetch(urljoin(url, "/robots.txt"))
    if st != 200:
        return 400 <= st < 500
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(body.splitlines())
    return rp.can_fetch(loop.UA, url)


def run_domain(entry: Dict[str, Any], *, fetch=None, fetch_as: Any = "live", spec: Optional[seo_measure.EmbedderSpec] = None,
               owner_inputs: Optional[dict] = None, citation_reviews: Optional[List[dict]] = None, today: Optional[_dt.date] = None,
               gsc_client: Any = "env", registry_version: str = "") -> dict:
    today = today or _dt.date.today()
    date = today.isoformat()
    cf = seo_audit.Cached(fetch or seo_audit._fetch)
    audit = seo_audit.technical_audit(entry, fetch=cf, fetch_as=fetch_as, today=today)
    recs = loop.recommend({"site_audit": audit["site_audit"]})["recommendations"] if audit.get("status") == "done" else None
    html = {}
    if audit.get("status") == "done":
        paths = [p["path"] for p in audit["site_audit"]["pages"]] + audit["site_audit"].get("crawled_pages", [])
        for path in dict.fromkeys(paths):
            st, body, headers = cf(urljoin(entry["origin"], path))
            if st == 200 and "html" in headers.get("content-type", "text/html"):
                html[path] = body
    competitor_html = {}
    for c in entry.get("competitors") or []:
        if _robots_allow(cf, c["url"]):
            st, body, _ = cf(c["url"])
            if st == 200:
                competitor_html[c["url"]] = body
    relevance = seo_measure.query_relevance(entry, html, spec, competitor_html=competitor_html)
    week = f"{today.isocalendar()[0]}-W{today.isocalendar()[1]:02d}"
    citations = seo_measure.ingest_citation_reviews(seo_measure.citation_queue(entry, week=week),
                                                    [r for r in (citation_reviews or []) if r.get("domain") in (None, entry["domain"])])
    vis = seo_measure.visibility(entry, owner_inputs=owner_inputs, gsc_client=gsc_client, today=today)
    metrics = {**{k: UNKNOWN for k in seo_registry.BASELINE_FIELDS}, **technical_metrics(audit, date)}
    for k, v in vis["values"].items():
        metrics[k] = v
    metrics["ai_search_citations"] = citations["ai_search_citations"]
    return {"schema": SNAPSHOT_SCHEMA, "domain": entry["domain"], "date": date, "registry_version": registry_version,
            "agentic_os_commit": os.environ.get("GITHUB_SHA") or UNKNOWN, "audit_status": audit.get("status"),
            "audit_error": audit.get("error"), "technical": audit.get("site_audit"), "recommendations": recs, "relevance": relevance,
            "citations": citations, "visibility": vis, "metrics": metrics}


# ── baselines and comparisons ─────────────────────────────────────────────────────────────────────────────────────────────────────

def baseline_from_markdown(text: str) -> Optional[dict]:
    """The machine-readable block of a BASELINE.md: a fenced ```mi-baseline block holding {"date", "metrics": {...}}."""
    m = _BLOCK.search(text)
    if not m:
        return None
    data = json.loads(m.group(1))
    if not seo_registry._valid_date(data.get("date")) or not isinstance(data.get("metrics"), dict):
        raise ValueError("an mi-baseline block needs a date (YYYY-MM-DD) and a metrics mapping")
    problems = seo_registry.baseline_problems("mi-baseline", {**{k: UNKNOWN for k in seo_registry.BASELINE_FIELDS}, **data["metrics"]})
    if problems:
        raise ValueError("; ".join(problems))
    return {"date": data["date"], "metrics": data["metrics"], "source": "BASELINE.md mi-baseline block"}


def load_baseline(entry: Dict[str, Any], baseline_dir: Optional[Path]) -> Tuple[Optional[dict], List[str]]:
    """The baseline to compare against, in this order: the site's BASELINE.md block, a day-0 snapshot next to it, the registry."""
    notes: List[str] = []
    if baseline_dir:
        md = baseline_dir / entry["domain"] / "BASELINE.md"
        if md.exists():
            b = baseline_from_markdown(md.read_text(encoding="utf-8"))
            if b:
                return b, notes
            notes.append(f"{entry['domain']}/BASELINE.md has no ```mi-baseline block")
        else:
            notes.append(f"{entry['domain']}/BASELINE.md does not exist yet")
        snaps = sorted((baseline_dir / "market-intelligence" / "snapshots" / entry["domain"]).glob("*.json")) \
            if (baseline_dir / "market-intelligence" / "snapshots" / entry["domain"]).exists() else []
        if snaps:
            s = json.loads(snaps[0].read_text(encoding="utf-8"))
            return {"date": s["date"], "metrics": s["metrics"], "source": f"day-0 snapshot {snaps[0].name}"}, notes
    reg = entry.get("baseline") or {}
    dates = sorted(v["measured_on"] for v in reg.values() if isinstance(v, dict))
    if dates:
        return {"date": dates[0], "metrics": reg, "source": "registry baseline"}, notes
    notes.append("no measured baseline: every registry baseline field is UNKNOWN")
    return None, notes


def _num(v: Any) -> Optional[float]:
    if isinstance(v, dict) and isinstance(v.get("value"), (int, float)) and not isinstance(v.get("value"), bool):
        return v["value"]
    return None


def compare(baseline: Optional[dict], current: dict) -> dict:
    """Per metric: baseline, current and the change. The change is UNKNOWN unless both sides were measured."""
    cur_date = _dt.date.fromisoformat(current["date"])
    rows = []
    for k in seo_registry.BASELINE_FIELDS:
        b = (baseline or {}).get("metrics", {}).get(k, UNKNOWN)
        c = current["metrics"].get(k, UNKNOWN)
        bn, cn = _num(b), _num(c)
        rows.append({"metric": k, "baseline": b if bn is not None else UNKNOWN, "current": c if cn is not None else UNKNOWN,
                     "change": (round(cn - bn, 4) if bn is not None and cn is not None else UNKNOWN)})
    if baseline is None:
        return {"domain": current["domain"], "baseline_date": UNKNOWN, "current_date": current["date"], "day": UNKNOWN, "milestone": UNKNOWN,
                "next_milestones": [], "rows": rows, "baseline_source": UNKNOWN}
    b_date = _dt.date.fromisoformat(baseline["date"])
    day = (cur_date - b_date).days
    milestone = next((f"day-{m}" for m in MILESTONES if abs(day - m) <= MILESTONE_WINDOW), "interim")
    return {"domain": current["domain"], "baseline_date": baseline["date"], "current_date": current["date"], "day": day, "milestone": milestone,
            "next_milestones": [{"milestone": f"day-{m}", "date": (b_date + _dt.timedelta(days=m)).isoformat()} for m in MILESTONES if m > day],
            "rows": rows, "baseline_source": baseline.get("source", "")}


# ── command line ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _summary_md(results: List[dict]) -> str:
    lines = ["# Market Intelligence weekly run", "", "| Domain | Audit | Findings | Recommendations | Pull request | Comparison |", "|---|---|---|---|---|---|"]
    for r in results:
        s = r["snapshot"]
        t = s.get("technical") or {}
        recs = s.get("recommendations") or {}
        pr = r.get("pr") or {}
        cmp_ = r.get("comparison") or {}
        lines.append(f"| {s['domain']} | {s['audit_status']} | {len(t.get('findings', [])) if t else UNKNOWN} | "
                     f"{recs.get('changes', 0)} change(s), {recs.get('information', 0)} information | {pr.get('outcome', 'none')} {pr.get('url', '')} | "
                     f"{cmp_.get('milestone', UNKNOWN)} (day {cmp_.get('day', UNKNOWN)}) |")
    lines += ["", "UNKNOWN means not measured in this run; the snapshot of each domain says why."]
    return "\n".join(lines) + "\n"


def cmd_run(args: argparse.Namespace, pr_token: Optional[str] = None) -> int:
    reg = seo_registry.load(Path(args.registry) if args.registry else None)
    names = args.domain or [d["domain"] for d in reg["domains"]]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    owner_inputs = json.loads(Path(args.owner_inputs).read_text()) if args.owner_inputs else None
    reviews = json.loads(Path(args.citation_reviews).read_text()) if args.citation_reviews else None
    spec = seo_measure.embedder_from_env()
    today = _dt.date.fromisoformat(args.date) if args.date else _dt.date.today()
    results, failed = [], 0
    for name in names:
        entry = seo_registry.domain(reg, name)
        snap = run_domain(entry, spec=spec, owner_inputs=owner_inputs, citation_reviews=reviews, today=today, registry_version=reg["registry_version"])
        baseline, notes = load_baseline(entry, Path(args.baseline_dir) if args.baseline_dir else None)
        comparison = {**compare(baseline, snap), "notes": notes}
        d = out / name
        d.mkdir(exist_ok=True)
        (d / "snapshot.json").write_text(json.dumps(redact(snap) if args.public else snap, indent=1, default=str), encoding="utf-8")
        (d / "comparison.json").write_text(json.dumps(comparison, indent=1), encoding="utf-8")
        (d / "citation_queue.json").write_text(json.dumps(snap["citations"], indent=1), encoding="utf-8")
        result = {"snapshot": snap, "comparison": comparison}
        if snap["audit_status"] != "done":
            failed += 1
        elif snap["recommendations"]:
            gaps = [{"query": q["query"], "reasons": q["content_gap"]["reasons"], "best_relevance": q["content_gap"]["best_relevance"],
                     **{k: snap["relevance"]["provenance"][k] for k in ("model_id", "version")}}
                    for q in snap["relevance"]["queries"] if q["content_gap"]["state"] == "candidate"]
            p = seo_prs.plan(entry, snap["recommendations"], date=snap["date"], extras={"content_gap_candidates": gaps})
            if p is not None:
                if not args.public:
                    (d / "recommendations.md").write_text(p.file_content, encoding="utf-8")
                if args.prs == "open":
                    token = pr_token or ""
                    if not token:
                        p.outcome, p.detail = "not_opened", "no GH_TOKEN: the owner must provide MI_SITE_PR_TOKEN (see the workflow header)"
                    else:
                        p = seo_prs.open_draft(p, dry_run=False, env={"GH_TOKEN": token})
                elif args.prs == "dry-run":
                    clone = str(Path(args.clone_from_dir) / name) if args.clone_from_dir else None
                    p = seo_prs.open_draft(p, dry_run=True, clone_from=clone) if clone else p
                result["pr"] = p.to_dict()
                (d / "pr.json").write_text(json.dumps(result["pr"], indent=1), encoding="utf-8")
        results.append(result)
    (out / "SUMMARY.md").write_text(_summary_md(results), encoding="utf-8")
    print(_summary_md(results))
    return 1 if failed else 0


def cmd_compare(args: argparse.Namespace) -> int:
    cur = json.loads(Path(args.current).read_text())
    bp = Path(args.baseline)
    if bp.suffix == ".md":
        base = baseline_from_markdown(bp.read_text(encoding="utf-8"))
    else:
        s = json.loads(bp.read_text())
        base = {"date": s["date"], "metrics": s["metrics"], "source": bp.name}
    print(json.dumps(compare(base, cur), indent=1))
    return 0


def main(argv: Optional[List[str]] = None, *, pr_token: Optional[str] = None) -> int:
    """``pr_token`` (for ``--prs open``) is handed in by the entry script, which reads it from the job's environment: an app module
    never reads a credential from the environment itself."""
    ap = argparse.ArgumentParser(prog="market_intelligence_weekly")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate"); v.add_argument("--registry")
    s = sub.add_parser("sites"); s.add_argument("--registry")
    r = sub.add_parser("run")
    r.add_argument("--registry"); r.add_argument("--out", required=True); r.add_argument("--domain", action="append")
    r.add_argument("--prs", choices=("plan", "dry-run", "open"), default="plan")
    r.add_argument("--owner-inputs"); r.add_argument("--citation-reviews"); r.add_argument("--baseline-dir"); r.add_argument("--clone-from-dir")
    r.add_argument("--date")
    r.add_argument("--public", action="store_true", help="outputs will be published (a public repository's artifacts): redact security findings")
    c = sub.add_parser("compare"); c.add_argument("--baseline", required=True); c.add_argument("--current", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "validate":
        reg = seo_registry.load(Path(args.registry) if args.registry else None)
        print(f"registry {reg['registry_version']}: {len(reg['domains'])} domains valid")
        return 0
    if args.cmd == "sites":
        print(seo_registry.origins(seo_registry.load(Path(args.registry) if args.registry else None)))
        return 0
    return cmd_run(args, pr_token) if args.cmd == "run" else cmd_compare(args)


__all__ = ["run_domain", "technical_metrics", "compare", "load_baseline", "baseline_from_markdown", "redact", "main"]

if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
