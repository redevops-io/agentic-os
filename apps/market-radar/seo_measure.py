"""Measurements beside the technical audit: query-to-page relevance and content gaps, AI-search citations, and visibility.

The rule for all three is the same: a value is either measured, with where it came from, or ``UNKNOWN`` with the reason. Nothing is
estimated to fill a gap.

* **Relevance** uses the existing hook (``agentic_os.content.relevance.make_relevance_fn``) with an injected embedder. Every reading
  records the embedder's model id, version and endpoint. Without an embedder every reading is ``UNKNOWN``. Relevance is an
  unvalidated, uncalibrated signal (docs/SEARCH_RELEVANCE.md): it is reported, never thresholded, and content-gap candidates (which
  rest on measured facts, see ``content_gap``) are listed for a person to review and never become a check-bearing recommendation.
* **AI-search citations** are recorded by a person in a review queue: which engine, which query, whether the site was cited and
  where. Nothing queries a search or answer engine automatically. Unreviewed items stay ``UNKNOWN``.
* **Visibility and conversions** come from Search Console through its API when non-interactive access already exists
  (``GSC_SA_KEY_FILE``), or from values the owner supplies with their source and date. Otherwise ``UNKNOWN``.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from agentic_os.content.relevance import PageText, make_relevance_fn, page_text_from_html

from . import seo_registry

UNKNOWN = seo_registry.UNKNOWN
THIN_TEXT_CHARS = 300     # a best-matching page with less visible text than this in its raw HTML cannot answer a query by itself
CITATION_ENGINES = {
    "chatgpt-search": "ChatGPT with search",
    "perplexity": "Perplexity",
    "google-ai-overviews": "Google Search AI Overviews / AI Mode",
    "bing-copilot": "Microsoft Copilot / Bing",
    "claude": "Claude with web search",
}
_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an and the of for to in on with by is are be or at from as your our how what why".split())


# ── relevance ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class EmbedderSpec:
    embedder: Any
    model_id: str
    version: str
    endpoint: str


def embedder_from_env(env: Optional[Dict[str, str]] = None) -> Optional[EmbedderSpec]:
    """``MI_RELEVANCE_EMBEDDER`` = ``sentence-transformers:<model>`` (in process) or ``http:<model>`` with ``MI_RELEVANCE_ENDPOINT``
    (an OpenAI-compatible embeddings server inside the trust boundary; ``HttpEmbedder`` refuses any other).
    ``MI_RELEVANCE_EMBEDDER_REVISION`` pins and records the model version. None when nothing is configured."""
    env = os.environ if env is None else env
    spec = (env.get("MI_RELEVANCE_EMBEDDER") or "").strip()
    if not spec:
        return None
    rev = (env.get("MI_RELEVANCE_EMBEDDER_REVISION") or "").strip()
    kind, _, model = spec.partition(":")
    from agentic_os.market.synthetic_research.embedder import HttpEmbedder, SentenceTransformerEmbedder  # noqa: PLC0415
    if kind == "sentence-transformers" and model:
        return EmbedderSpec(SentenceTransformerEmbedder(model, revision=rev), model, rev, "in-process (sentence-transformers)")
    if kind == "http" and model:
        url = (env.get("MI_RELEVANCE_ENDPOINT") or "").strip()
        e = HttpEmbedder(url, model, revision=rev)
        return EmbedderSpec(e, model, rev, urlsplit(url)._replace(query="", fragment="").geturl().rstrip("/") + "/v1/embeddings")
    raise ValueError("MI_RELEVANCE_EMBEDDER must be sentence-transformers:<model> or http:<model>")


class _Pages:
    def __init__(self, html_by_url: Dict[str, str]):
        self._h = html_by_url

    def page_text(self, page_url: str) -> Optional[PageText]:
        html = self._h.get(page_url)
        return page_text_from_html(html) if html else None


@dataclass
class _Obs:
    query: str
    page_url: str
    site_id: str = ""


def _tokens(text: str) -> List[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


def lexical_coverage(query: str, text: PageText) -> float:
    """Share of the query's words that appear in the page's title, first heading or description: a deterministic, explainable
    reading that needs no model (and says nothing about meaning)."""
    q = set(_tokens(query))
    if not q:
        return 0.0
    have = set(_tokens(" ".join((text.title, text.h1, text.meta_description))))
    return round(len(q & have) / len(q), 3)


def content_gap(readings: List[dict], best: List[dict], texts: Dict[str, PageText], site: str) -> dict:
    """A content-gap CANDIDATE needs a measured reason that does not depend on a threshold nobody calibrated: no word of the query
    appears in any page's title, first heading or description, or the best-matching page has almost no visible text in its raw
    HTML. Embedding relevance is reported beside it (uncalibrated: with the default clamp01 map unrelated text still scores high)."""
    if not readings:
        return {"state": "not_assessable", "reasons": ["no page of the site was read"]}
    reasons = []
    if max(r["lexical"] for r in readings) == 0:
        reasons.append("no word of the query appears in any page's title, first heading or description")
    page = best[0]["page"] if best else sorted(readings, key=lambda r: -r["lexical"])[0]["page"]
    t = texts.get(urljoin(site, page))
    chars = len(" ".join((t.title, t.h1, t.meta_description, t.body_text)).strip()) if t else 0
    if chars < THIN_TEXT_CHARS:
        reasons.append(f"the best-matching page {page} has {chars} characters of visible text in its raw HTML")
    return {"state": "candidate" if reasons else "no_gap_signal", "reasons": reasons, "page": page, "visible_chars": chars,
            "best_relevance": best[0]["relevance"] if best else UNKNOWN,
            "note": "best_relevance is an uncalibrated embedding similarity; a person decides whether a page should answer this query"}


def query_relevance(entry: Dict[str, Any], html_by_path: Dict[str, str], spec: Optional[EmbedderSpec], *,
                    competitor_html: Optional[Dict[str, str]] = None, top: int = 3) -> dict:
    """Per target query: the best pages by embedding relevance (or UNKNOWN), lexical coverage, and the content-gap reading."""
    site = entry["origin"].rstrip("/")
    html_by_url = {urljoin(site, p): h for p, h in html_by_path.items() if h}
    competitor_html = competitor_html or {}
    texts = {u: page_text_from_html(h) for u, h in html_by_url.items()}
    provenance = {"model_id": spec.model_id, "version": spec.version or UNKNOWN, "endpoint": spec.endpoint} if spec else \
        {"model_id": UNKNOWN, "version": UNKNOWN, "endpoint": UNKNOWN, "reason": "no embedder configured for this run (MI_RELEVANCE_EMBEDDER)"}
    fn = make_relevance_fn(spec.embedder, _Pages({**html_by_url, **competitor_html}), embedder_revision=spec.version or None,
                           thread_affine=True) if spec else None
    out = []
    seen_revisions = set()
    for q in entry["target_queries"]:
        readings = []
        for url in sorted(html_by_url):
            row: Dict[str, Any] = {"page": urlsplit(url).path or "/", "lexical": lexical_coverage(q, texts[url])}
            if fn is None:
                row.update({"relevance": UNKNOWN, "source": "unavailable:no_embedder"})
            else:
                r = fn(_Obs(q, url, entry["domain"]))
                row.update({"relevance": round(r.value, 4) if r.value is not None else UNKNOWN, "source": r.source,
                            "embedder": r.embedder_name, "embedder_revision": r.embedder_revision or UNKNOWN,
                            "page_text_hash": r.page_text_hash, "provenance_incomplete": r.provenance_incomplete})
                if r.embedder_revision:
                    seen_revisions.add(r.embedder_revision)
            readings.append(row)
        measured = [r for r in readings if r["relevance"] != UNKNOWN]
        best = sorted(measured, key=lambda r: -r["relevance"])[:top]
        lex = sorted(readings, key=lambda r: -r["lexical"])[:top]
        gap = content_gap(readings, best, texts, site)
        comp = []
        for curl in sorted(competitor_html):
            if fn is None:
                comp.append({"url": curl, "relevance": UNKNOWN, "source": "unavailable:no_embedder"}); continue
            r = fn(_Obs(q, curl, "competitor"))
            comp.append({"url": curl, "relevance": round(r.value, 4) if r.value is not None else UNKNOWN, "source": r.source})
        out.append({"query": q, "best_pages": best, "best_lexical": lex, "content_gap": gap, "competitors": comp})
    if spec and provenance["version"] == UNKNOWN and seen_revisions:
        provenance["version"] = sorted(seen_revisions)[0]          # the hook's behavioural fingerprint (probe:<sha>) when no pin was given
    return {"provenance": provenance, "pages_read": len(html_by_url), "queries": out,
            "competitor_pages": sorted(competitor_html) or [], "competitors_registered": len(entry.get("competitors") or []),
            "note": "relevance is a search-matching similarity, not a ranking prediction; thresholds are uncalibrated"}


# ── AI-search citations: a person reviews, nothing is queried automatically ─────────────────────────────────────────────────────────

def citation_item_id(domain: str, engine: str, query: str) -> str:
    return hashlib.sha256(f"{domain}|{engine}|{query.strip().lower()}".encode()).hexdigest()[:16]


def citation_queue(entry: Dict[str, Any], engines: Optional[List[str]] = None, *, week: str = "") -> dict:
    engines = engines or list(entry.get("citation_engines") or CITATION_ENGINES)
    items = [{"id": citation_item_id(entry["domain"], e, q), "domain": entry["domain"], "engine": e, "engine_name": CITATION_ENGINES.get(e, e),
              "query": q, "status": "pending_review", "cited": UNKNOWN, "cited_urls": [], "observed_on": None, "reviewer": None, "notes": ""}
             for e in engines for q in entry["target_queries"]]
    return {"domain": entry["domain"], "week": week, "items": items,
            "method": "A person asks the engine the query in its own interface, signed in as themselves, and records whether an answer "
                      "cites a page of the domain and which. Nothing in this workflow sends queries to a search or answer engine.",
            "fields": {"cited": "true | false (UNKNOWN until reviewed)", "cited_urls": "pages of the domain the answer cited",
                       "observed_on": "YYYY-MM-DD", "reviewer": "who looked"}}


def ingest_citation_reviews(queue: dict, reviews: List[dict]) -> dict:
    """Merge a person's reviews into the queue. A review without a boolean ``cited`` and a date is not accepted; counts are made
    only over reviewed items, and with none reviewed the total is UNKNOWN."""
    by_id = {it["id"]: dict(it) for it in queue["items"]}
    rejected = []
    for r in reviews:
        it = by_id.get(r.get("id"))
        if it is None:
            rejected.append({"id": r.get("id"), "reason": "not in the queue"}); continue
        if not isinstance(r.get("cited"), bool) or not seo_registry._valid_date(r.get("observed_on")) or not r.get("reviewer"):
            rejected.append({"id": r.get("id"), "reason": "cited must be true or false, with observed_on and reviewer"}); continue
        it.update({"status": "reviewed", "cited": r["cited"], "cited_urls": list(r.get("cited_urls") or []), "observed_on": r["observed_on"],
                   "reviewer": r["reviewer"], "notes": str(r.get("notes") or "")[:500]})
    items = list(by_id.values())
    reviewed = [i for i in items if i["status"] == "reviewed"]
    total = UNKNOWN if not reviewed else {"value": sum(1 for i in reviewed if i["cited"]), "of_reviewed": len(reviewed),
                                          "measured_on": max(i["observed_on"] for i in reviewed), "source": "manual review queue"}
    return {**queue, "items": items, "reviewed": len(reviewed), "pending": len(items) - len(reviewed), "ai_search_citations": total,
            "rejected": rejected}


# ── visibility and conversions ────────────────────────────────────────────────────────────────────────────────────────────────────

VISIBILITY_FIELDS = ("search_console_clicks_28d", "search_console_impressions_28d", "indexed_pages", "visitors_30d", "conversions_30d")


def visibility(entry: Dict[str, Any], *, owner_inputs: Optional[Dict[str, Any]] = None, gsc_client: Any = "env",
               today: Optional[_dt.date] = None) -> dict:
    """Visibility readings for one domain. Search Console is read only through an existing service account (``GSC_SA_KEY_FILE``);
    anything else is a value the owner supplied (``{value, measured_on, source}``) or UNKNOWN with the reason."""
    today = today or _dt.date.today()
    out: Dict[str, Any] = {f: UNKNOWN for f in VISIBILITY_FIELDS}
    reasons: Dict[str, str] = {}
    if gsc_client == "env":
        from agentic_os.integrations.gsc import gsc_from_env  # noqa: PLC0415
        gsc_client = gsc_from_env()
    if gsc_client is None or not gsc_client.connected():
        for f in ("search_console_clicks_28d", "search_console_impressions_28d", "indexed_pages"):
            reasons[f] = "owner-provided input: no non-interactive Search Console access is configured (GSC_SA_KEY_FILE)"
    else:
        from agentic_os.integrations.gsc import property_for_domain  # noqa: PLC0415
        prop = property_for_domain(gsc_client, entry["domain"])
        if not prop:
            for f in ("search_console_clicks_28d", "search_console_impressions_28d"):
                reasons[f] = "the Search Console service account has no property for this domain"
        else:
            rows = gsc_client.search_analytics(prop, days=28, dimensions=("date",))
            if rows:
                for f, k in (("search_console_clicks_28d", "clicks"), ("search_console_impressions_28d", "impressions")):
                    out[f] = {"value": int(sum(r.get(k, 0) for r in rows)), "measured_on": today.isoformat(), "source": f"search-console-api:{prop}"}
            else:
                for f in ("search_console_clicks_28d", "search_console_impressions_28d"):
                    reasons[f] = "Search Console returned no rows (no data or an error: the client does not tell them apart)"
        reasons["indexed_pages"] = "the Search Console API has no index-coverage report: owner-provided input (Page indexing report)"
    for f in ("visitors_30d", "conversions_30d"):
        reasons[f] = "owner-provided input: no analytics read access is configured for this workflow"
    owner = (owner_inputs or {}).get(entry["domain"]) or {}
    problems = []
    for f, v in owner.items():
        if f not in VISIBILITY_FIELDS:
            problems.append(f"{f} is not a visibility field"); continue
        p = seo_registry.baseline_problems(entry["domain"], {**{k: UNKNOWN for k in seo_registry.BASELINE_FIELDS}, f: v})
        if p:
            problems += p; continue
        if out[f] == UNKNOWN and not seo_registry.is_unknown(v):
            out[f] = {**v, "source": f"owner-provided: {v['source']}"}
            reasons.pop(f, None)
    return {"domain": entry["domain"], "values": out, "unknown_reasons": {k: v for k, v in reasons.items() if out.get(k) == UNKNOWN},
            "owner_input_problems": problems}


__all__ = ["EmbedderSpec", "embedder_from_env", "query_relevance", "lexical_coverage", "citation_queue", "ingest_citation_reviews",
           "visibility", "UNKNOWN", "CITATION_ENGINES", "VISIBILITY_FIELDS", "content_gap", "THIN_TEXT_CHARS"]
