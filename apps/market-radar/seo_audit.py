"""The weekly technical SEO audit of one registered site: ``loop.site_audit`` plus what a search engine and an AI search crawler
also need to read a site correctly.

``loop.site_audit`` already reads robots.txt, the sitemap and every listed page (status, title, description, canonical, noindex,
first heading, orphans, link form). This adds, on the same fetches (each address is read once per audit):

* crawler access: robots.txt rules for search and AI-retrieval crawlers (reported as findings when they are blocked) and for
  model-training crawlers (reported as they are, never as a finding: allowing training is the owner's decision, not a fix);
* sitemap reconciliation against a crawl: indexable pages the site links to that the sitemap does not list;
* broken internal links, soft 404s, the http and www redirects, and private paths that must not answer 200;
* structured data: every JSON-LD block parses, names schema.org, and carries the fields its type needs;
* freshness: the newest date a page states (sitemap lastmod, JSON-LD dates, article meta, Last-Modified). A page with no date is
  counted as UNKNOWN, never as fresh or stale.

Every finding carries a machine check (``run_check``), so ``radar.verify_change`` and ``radar.reassess`` re-test it on the live
site exactly as they do the loop's own findings. Nothing here writes anywhere; every request is a GET.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

from . import loop

UNKNOWN = "UNKNOWN"
Fetch = Callable[[str], Tuple[int, str, dict]]
FetchAs = Callable[[str, str], Tuple[int, str, dict]]

# Crawlers that put a site into search results or fetch it to answer a person's question. Blocking one is a finding.
SEARCH_CRAWLERS = {
    "Googlebot": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "Bingbot": "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
    "OAI-SearchBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot",
    "ChatGPT-User": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ChatGPT-User/1.0; +https://openai.com/bot",
    "Claude-SearchBot": "Mozilla/5.0 (compatible; Claude-SearchBot/1.0; +https://www.anthropic.com)",
    "Claude-User": "Mozilla/5.0 (compatible; Claude-User/1.0; +https://www.anthropic.com)",
    "PerplexityBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
    "Perplexity-User": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Perplexity-User/1.0; +https://perplexity.ai/perplexity-user)",
    "Applebot": "Mozilla/5.0 (compatible; Applebot/0.1; +http://www.apple.com/go/applebot)",
    "DuckDuckBot": "DuckDuckBot/1.1; (+http://duckduckgo.com/duckduckbot.html)",
}
# Model-training crawlers (and robots-only control tokens). Their state is reported, never changed by a recommendation.
TRAINING_CRAWLERS = ("GPTBot", "ClaudeBot", "Google-Extended", "CCBot", "Applebot-Extended", "Bytespider", "meta-externalagent")
BINARY_EXT = (".pdf", ".zip", ".gz", ".dmg", ".exe", ".msi", ".deb", ".appimage", ".mp4", ".mov", ".webm", ".png", ".jpg", ".jpeg",
              ".gif", ".webp", ".svg", ".ico", ".woff", ".woff2", ".css", ".js", ".json", ".xml", ".txt")
JSONLD_REQUIRED = {
    "Organization": ("name", "url"), "WebSite": ("name", "url"), "BreadcrumbList": ("itemListElement",),
    "Article": ("headline",), "BlogPosting": ("headline",), "NewsArticle": ("headline",), "ScholarlyArticle": ("headline",),
    "SoftwareApplication": ("name",), "WebApplication": ("name",), "MobileApplication": ("name",), "Dataset": ("name", "description"),
    "WebPage": ("name",), "FAQPage": ("mainEntity",), "Person": ("name",), "Product": ("name",),
}
CHECK_KINDS = ("robots_names_sitemap", "robots_allows", "link_ok", "jsonld_valid", "unknown_path_404", "redirects_to", "fresh_within",
               "protected", "lastmod_varied")
_UA = loop.UA


def _fetch(url: str) -> Tuple[int, str, dict]:
    return loop._fetch(url)


def _fetch_as(url: str, ua: str) -> Tuple[int, str, dict]:
    with httpx.Client(timeout=15.0, follow_redirects=False, headers={"User-Agent": ua, "Accept": loop.ACCEPT}) as c:
        r = c.get(url)
        return r.status_code, r.text[:200_000], {k.lower(): v for k, v in r.headers.items()}


class Cached:
    """One read per address per audit. A transport failure is status 0: the audit reports it as not measured, never as a 404."""

    def __init__(self, fetch: Fetch):
        self._fetch, self.cache, self.errors = fetch, {}, {}

    def __call__(self, url: str) -> Tuple[int, str, dict]:
        if url not in self.cache:
            try:
                self.cache[url] = self._fetch(url)
            except Exception as e:  # noqa: BLE001  a site that does not answer is a reading, not a crash
                self.errors[url] = type(e).__name__
                self.cache[url] = (0, "", {})
        return self.cache[url]


class _Facts(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.jsonld: List[str] = []
        self.meta: Dict[str, str] = {}
        self.links: List[str] = []
        self.robots, self.canonical = "", None
        self._ld: Optional[List[str]] = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script" and a.get("type", "").lower().strip() == "application/ld+json":
            self._ld = []
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key:
                self.meta[key] = a.get("content", "")
            if key == "robots":
                self.robots = a.get("content", "").lower()
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonical = a.get("href", "")
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"])

    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            self.jsonld.append("".join(self._ld))
            self._ld = None

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)


def page_facts(body: str) -> _Facts:
    f = _Facts()
    try:
        f.feed(body)
    except Exception:  # noqa: BLE001  unreadable markup is reported through the facts it lacks
        pass
    return f


def _norm(site: str, base_path: str, href: str) -> Optional[str]:
    """The internal path a link points to, or None for another host, a fragment-only link or a non-http scheme."""
    href = href.strip()
    if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    u = urlsplit(urljoin(site + base_path, href))
    if u.scheme not in ("http", "https") or (u.netloc and u.netloc != urlsplit(site).netloc):
        return None
    return u.path or "/"


def _date(s: Any) -> Optional[_dt.date]:
    if not isinstance(s, str) or not s.strip():
        return None
    s = s.strip()
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return _dt.date.fromisoformat(s[:10])
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(s).date()
    except (TypeError, ValueError, IndexError):
        return None


def _nodes(data: Any) -> List[dict]:
    out: List[dict] = []
    if isinstance(data, list):
        for x in data:
            out += _nodes(x)
    elif isinstance(data, dict):
        out.append(data)
        if isinstance(data.get("@graph"), list):
            out += _nodes(data["@graph"])
    return out


def _types(node: dict) -> List[str]:
    t = node.get("@type")
    return [x for x in (t if isinstance(t, list) else [t]) if isinstance(x, str)]


def structured_data(blocks: List[str]) -> dict:
    """Parse every JSON-LD block. Errors are what a validator would refuse; ``rating_markup`` lists review/rating properties that
    a person must confirm match visible content (they are not errors: they may be true)."""
    errors, types, rating, dates = [], [], [], []
    for i, raw in enumerate(blocks):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as e:
            errors.append(f"block {i + 1} is not valid JSON ({type(e).__name__})"); continue
        tops = data if isinstance(data, list) else [data]
        for top in tops:
            if not isinstance(top, dict):
                errors.append(f"block {i + 1} is not an object"); continue
            if "schema.org" not in json.dumps(top.get("@context", "")):
                errors.append(f"block {i + 1} has no schema.org @context")
        for n in _nodes(data):
            ts = _types(n)
            if not ts and "@graph" not in n and set(n) - {"@context", "@id"}:
                errors.append(f"block {i + 1}: a node has no @type"); continue
            for t in ts:
                types.append(t)
                for field in JSONLD_REQUIRED.get(t, ()):
                    if n.get(field) in (None, "", []):
                        errors.append(f"{t} lacks {field}")
                if t == "BreadcrumbList" and isinstance(n.get("itemListElement"), list):
                    for k, item in enumerate(n["itemListElement"]):
                        if not isinstance(item, dict) or not isinstance(item.get("position"), int) or not item.get("name"):
                            if not (isinstance(item, dict) and isinstance(item.get("item"), dict) and item["item"].get("name")):
                                errors.append(f"BreadcrumbList item {k + 1} lacks position or name")
            for k in ("aggregateRating", "review", "reviewRating"):
                if k in n:
                    rating.append(f"{'/'.join(ts) or 'node'}.{k}")
            for k in ("dateModified", "datePublished"):
                if _date(n.get(k)):
                    dates.append(_date(n.get(k)))
    return {"blocks": len(blocks), "types": sorted(set(types)), "errors": errors, "rating_markup": rating, "dates": dates}


def page_dates(f: "_Facts", headers: dict, lastmod: Optional[str], today: _dt.date) -> List[_dt.date]:
    """Every date the page states about itself: JSON-LD dates, article meta, the sitemap's lastmod, Last-Modified. Future dates are
    dropped (a date that has not happened says nothing about freshness)."""
    dates = list(structured_data(f.jsonld)["dates"])
    for k in ("article:modified_time", "article:published_time", "og:updated_time"):
        if _date(f.meta.get(k)):
            dates.append(_date(f.meta.get(k)))
    for d in (_date(lastmod), _date(headers.get("last-modified"))):
        if d:
            dates.append(d)
    return [d for d in dates if d <= today + _dt.timedelta(days=1)]


def sitemap_entries(site: str, fetch: Fetch, robots_body: str = "") -> Tuple[Dict[str, Optional[str]], List[str]]:
    """``{path: lastmod or None}`` for every URL of this host in the site's sitemaps, and the sitemap addresses read."""
    queue = [urlsplit(m).path for m in re.findall(r"(?im)^sitemap:\s*(\S+)", robots_body)] + ["/sitemap-index.xml", "/sitemap.xml"]
    out: Dict[str, Optional[str]] = {}
    read, seen = [], set()
    while queue and len(seen) < 12:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        st, body, _ = fetch(urljoin(site, sm))
        if st != 200:
            continue
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            continue
        read.append(sm)
        if root.tag.endswith("sitemapindex"):
            queue += [urlsplit(e.text.strip()).path for e in root.iter() if e.tag.endswith("loc") and e.text]
            continue
        for url in root:
            loc = next((e.text.strip() for e in url if e.tag.endswith("loc") and e.text), None)
            lm = next((e.text.strip() for e in url if e.tag.endswith("lastmod") and e.text), None)
            if loc and urlsplit(loc).netloc == urlsplit(site).netloc:
                out[urlsplit(loc).path or "/"] = lm
    return out, read


def _robots(site: str, fetch: Fetch) -> Tuple[int, str, Optional[urllib.robotparser.RobotFileParser]]:
    st, body, _ = fetch(urljoin(site, "/robots.txt"))
    if st == 200:
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(body.splitlines())
        return st, body, rp
    return st, "", None


def _robots_verdict(st: int, rp, agent: str, url: str) -> str:
    if rp is not None:
        return "allowed" if rp.can_fetch(agent, url) else "disallowed"
    if 400 <= st < 500:
        return "allowed"            # no robots.txt: every crawler may read the site (RFC 9309 2.3.1.3)
    return UNKNOWN                  # 5xx or no answer: crawlers treat the site as fully disallowed or retry; not measured here


def crawler_access(site: str, fetch: Fetch, fetch_as: Optional[FetchAs]) -> dict:
    st, _, rp = _robots(site, fetch)
    home = urljoin(site, "/")
    search = {}
    for agent, ua in SEARCH_CRAWLERS.items():
        row = {"robots": _robots_verdict(st, rp, agent, home), "edge_status": UNKNOWN}
        if fetch_as is not None:
            try:
                row["edge_status"] = fetch_as(home, ua)[0]
            except Exception:  # noqa: BLE001
                row["edge_status"] = UNKNOWN
        search[agent] = row
    training = {agent: _robots_verdict(st, rp, agent, home) for agent in TRAINING_CRAWLERS}
    return {"robots_status": st, "search": search, "training": training,
            "edge_note": "edge_status was read with the crawler's user-agent string only; an edge that verifies crawlers by address "
                         "can treat the real crawler differently, so a refusal here is a lead to confirm, not a measurement of the crawler"}


def _finding(code: str, page: str, detail: str, check: dict, severity: str = "medium", fid: Optional[str] = None) -> dict:
    f = loop._finding(code, page, detail, check, severity)
    if fid:
        f["id"] = fid
    return f


def _redirect_target(fetch: Fetch, url: str) -> Tuple[int, str]:
    st, _, h = fetch(url)
    return st, urljoin(url, h.get("location", "")) if 300 <= st < 400 else ""


def _final_status(fetch: Fetch, url: str, hops: int = 3) -> int:
    for _ in range(hops + 1):
        st, _, h = fetch(url)
        if 300 <= st < 400 and h.get("location"):
            url = urljoin(url, h["location"]); continue
        return st
    return 310


def _probe_path(site: str) -> str:
    return "/mi-probe-" + hashlib.sha256(site.encode()).hexdigest()[:12] + "/"


def technical_audit(entry: Dict[str, Any], *, fetch: Optional[Fetch] = None, fetch_as: Any = "live",
                    today: Optional[_dt.date] = None) -> dict:
    """Audit one registry entry (``seo_registry.domain``). ``fetch``/``fetch_as`` are injectable for tests; ``fetch_as=None`` skips
    the per-crawler requests (their edge status is then UNKNOWN)."""
    if fetch_as == "live":
        fetch_as = _fetch_as
    site = entry["origin"].rstrip("/")
    host = urlsplit(site).hostname or ""
    today = today or _dt.date.today()
    cf = Cached(fetch or _fetch)
    limit = int(entry.get("max_pages") or loop.DEFAULT_PAGES)
    base = loop.site_audit({"site": site, "max_pages": limit}, fetch=cf)
    if base.get("status") != "done":
        return {"status": "error", "domain": entry.get("domain"), "error": base.get("error")}
    audit = base["site_audit"]
    findings: List[dict] = list(audit["findings"])
    notes: List[str] = []

    # robots.txt and the sitemap, with dates
    rst, robots_body, _ = _robots(site, cf)
    if rst == 200 and not re.search(r"(?im)^sitemap:\s*\S+", robots_body):
        findings.append(_finding("ROBOTS_SITEMAP", "/robots.txt", "robots.txt names no sitemap", {"kind": "robots_names_sitemap", "path": "/robots.txt"}, "low"))
    listed, sitemaps_read = sitemap_entries(site, cf, robots_body)
    want = urlsplit(entry.get("content_inventory", {}).get("sitemap_url", "")).path
    if want and want not in sitemaps_read:
        notes.append(f"the registry's sitemap {want} was not read as a sitemap (read: {', '.join(sitemaps_read) or 'none'})")
    lastmods = [v for v in listed.values() if v]
    if len(listed) > 5 and len(lastmods) == len(listed) and len(set(lastmods)) == 1:
        findings.append(_finding("LASTMOD_UNIFORM", "/sitemap", f"all {len(listed)} sitemap URLs carry the same lastmod {lastmods[0]}: a build time, not a content date",
                                 {"kind": "lastmod_varied", "path": "/"}, "low"))
    future = sorted(p for p, v in listed.items() if _date(v) and _date(v) > today + _dt.timedelta(days=1))
    if future:
        notes.append(f"{len(future)} sitemap lastmod value(s) are in the future: {', '.join(future[:5])}")

    # crawler access
    access = crawler_access(site, cf, fetch_as)
    for agent, row in access["search"].items():
        if isinstance(row["edge_status"], int) and row["edge_status"] >= 400:
            notes.append(f"the home page answered {row['edge_status']} to the {agent} user-agent string (a lead to confirm: see crawler_access.edge_note)")
        if row["robots"] == "disallowed":
            findings.append(_finding("SEARCH_CRAWLER_BLOCKED", "/robots.txt", f"robots.txt disallows {agent} from the home page",
                                     {"kind": "robots_allows", "agent": agent, "path": "/"}, "high", fid=f"SEARCH_CRAWLER_BLOCKED:{agent}"))

    # pages: structured data, dates, links
    pages_read = [p["path"] for p in audit["pages"]]
    sd_summary: Dict[str, dict] = {}
    fresh = {"fresh": 0, "stale": 0, "unknown": 0}
    link_sources: Dict[str, set] = {}
    freshness_days = int(entry.get("freshness_days") or 365)
    for path in pages_read:
        st, body, headers = cf(urljoin(site, path))
        if st != 200:
            continue
        f = page_facts(body)
        sd = structured_data(f.jsonld)
        sd_summary[path] = {k: sd[k] for k in ("blocks", "types", "errors", "rating_markup")}
        if sd["errors"]:
            findings.append(_finding("STRUCTURED_DATA", path, "; ".join(sd["errors"][:5]), {"kind": "jsonld_valid", "path": path}))
        dates = page_dates(f, headers, listed.get(path), today)
        if not dates:
            fresh["unknown"] += 1
        elif (today - max(dates)).days > freshness_days:
            fresh["stale"] += 1
            findings.append(_finding("STALE", path, f"newest date the page states is {max(dates).isoformat()} (more than {freshness_days} days ago)",
                                     {"kind": "fresh_within", "path": path, "days": freshness_days}, "low"))
        else:
            fresh["fresh"] += 1
        for h in f.links:
            t = _norm(site, path, h)
            if t is not None:
                link_sources.setdefault(t, set()).add(path)

    # The crawl: from the home page and every sitemap page, follow internal links breadth-first. Each target is checked once;
    # a page the sitemap does not list is read, its links are followed, and it is reported when it is indexable.
    budget = int(entry.get("max_link_checks") or 300)
    broken: Dict[str, List[str]] = {}
    not_listed, crawled, checked, skipped = [], [], 0, 0
    listed_paths = set(listed) | set(pages_read)
    if "/" not in listed_paths:
        home, st, body = "/", 0, ""
        for _ in range(4):                       # a home page that redirects within the site (to /research, say) is crawled where it lands
            st, body, h = cf(urljoin(site, home))
            nxt = urlsplit(urljoin(site + home, h.get("location", ""))) if 300 <= st < 400 else None
            if nxt is None or nxt.netloc != urlsplit(site).netloc or nxt.scheme != "https":
                break
            home = nxt.path or "/"
        if st == 200:
            crawled.append(home)
            for h in page_facts(body).links:
                t = _norm(site, home, h)
                if t is not None:
                    link_sources.setdefault(t, set()).add(home)
    done: set = set()
    while True:
        todo = sorted(t for t in link_sources if t not in done)
        if not todo:
            break
        for target in todo:
            done.add(target)
            if target.lower().endswith(BINARY_EXT) or target.startswith("/cdn-cgi/"):   # files, and the CDN's own endpoints
                skipped += 1; continue
            if target in listed_paths or loop._other_form(target) in listed_paths:
                st = cf(urljoin(site, target))[0] if target in listed_paths else 200
            else:
                if checked >= budget:
                    skipped += 1; continue
                checked += 1
                st = _final_status(cf, urljoin(site, target))
                if st == 200:
                    b = cf(urljoin(site, target))[1]
                    pf = page_facts(b)
                    if "<html" in b[:2000].lower():
                        crawled.append(target)
                    canon = urlsplit(urljoin(site, pf.canonical)).path if pf.canonical else target
                    if "noindex" not in pf.robots and canon == target and "<html" in b[:2000].lower():
                        not_listed.append(target)
                    for h in pf.links:
                        t = _norm(site, target, h)
                        if t is not None:
                            link_sources.setdefault(t, set()).add(target)
            if st >= 400:
                for src in link_sources[target]:
                    broken.setdefault(src, []).append(target)
    if not listed:
        not_listed = []          # without a sitemap every page is unlisted: the SITE finding says so once
    for src, targets in sorted(broken.items()):
        findings.append(_finding("BROKEN_LINK", src, f"{len(targets)} internal link(s) answer an error: {', '.join(sorted(targets)[:5])}",
                                 {"kind": "link_ok", "path": src, "targets": sorted(targets)[:20]}, "high"))
    for t in not_listed:
        findings.append(_finding("NOT_IN_SITEMAP", t, "an indexable page the site links to is not in the sitemap", {"kind": "in_sitemap", "path": t}, "low"))

    # soft 404, redirects, private paths
    probe = _probe_path(site)
    if cf(urljoin(site, probe))[0] == 200:
        findings.append(_finding("SOFT_404", "/", f"an address that does not exist ({probe}) answers 200", {"kind": "unknown_path_404"}, "high"))
    redirects = {}
    for name, url in (("http", f"http://{host}/"), ("www", f"https://www.{host}/")):
        st, loc = _redirect_target(cf, url)
        redirects[name] = {"status": st or UNKNOWN, "location": loc}
        ok = st in (301, 308) and loc.rstrip("/") == site
        if name == "http" and st and not ok:
            findings.append(_finding("HTTPS_REDIRECT", "/", f"http://{host}/ answers {st} {loc}".strip(), {"kind": "redirects_to", "url": url, "to": site + "/"}, "medium"))
        if name == "www" and st and not ok:          # no answer (no www name) is fine; anything but a permanent redirect to the apex is a second copy
            findings.append(_finding("WWW_REDIRECT", "/", f"https://www.{host}/ answers {st} {loc}".strip() + " instead of a permanent redirect to the apex",
                                     {"kind": "redirects_to", "url": url, "to": site + "/"}, "medium"))
    for p in entry.get("private_paths") or []:
        if cf(urljoin(site, p))[0] == 200:
            findings.append(_finding("PRIVATE_EXPOSED", p, "a private path answers 200 without credentials", {"kind": "protected", "path": p}, "high"))

    by_code: Dict[str, int] = {}
    for f in findings:
        by_code[f["code"]] = by_code.get(f["code"], 0) + 1
    audit.update({
        "findings": findings, "by_code": by_code, "notes": notes, "sitemaps_read": sitemaps_read, "crawler_access": access,
        "structured_data": sd_summary, "freshness": fresh, "redirects": redirects, "transport_errors": dict(cf.errors),
        "crawled_pages": sorted(set(crawled)), "links": {"internal_targets": len(link_sources), "checked_outside_sitemap": checked, "not_checked": skipped},
        "pages_indexable": sum(1 for p in audit["pages"] if p["status"] == 200 and not p["noindex"]),
    })
    return {"status": "done", "domain": entry.get("domain"), "site_audit": audit,
            "summary": f"{audit['pages_audited']} pages audited on {site}: {len(findings)} findings ({', '.join(f'{k} {v}' for k, v in sorted(by_code.items())) or 'none'})"}


def run_check(site: str, check: dict, fetch: Fetch) -> Tuple[bool, str]:
    """The machine checks of the findings above, against the live site. ``loop.run_check`` hands these kinds over."""
    kind, path = check.get("kind"), check.get("path", "/")
    if kind == "robots_names_sitemap":
        st, body, _ = fetch(urljoin(site, "/robots.txt"))
        ok = st == 200 and bool(re.search(r"(?im)^sitemap:\s*\S+", body))
        return ok, "robots.txt names a sitemap" if ok else f"robots.txt ({st}) names no sitemap"
    if kind == "robots_allows":
        st, _, rp = _robots(site, fetch)
        v = _robots_verdict(st, rp, check.get("agent", "*"), urljoin(site, path))
        return v == "allowed", f"{check.get('agent')}: {v}"
    if kind == "link_ok":
        st, body, _ = fetch(urljoin(site, path))
        if st != 200:
            return False, f"HTTP {st}"
        now = {t for t in (_norm(site, path, h) for h in page_facts(body).links) if t}
        bad = [t for t in check.get("targets", []) if t in now and _final_status(fetch, urljoin(site, t)) >= 400]
        return not bad, ("still links to " + ", ".join(bad[:5])) if bad else "every flagged link answers or is gone"
    if kind == "jsonld_valid":
        st, body, _ = fetch(urljoin(site, path))
        if st != 200:
            return False, f"HTTP {st}"
        errs = structured_data(page_facts(body).jsonld)["errors"]
        return not errs, "; ".join(errs[:3]) if errs else "structured data parses and is complete"
    if kind == "unknown_path_404":
        st = fetch(urljoin(site, _probe_path(site)))[0]
        return st == 404 or st == 410, f"an unknown address answers {st}"
    if kind == "redirects_to":
        st, loc = _redirect_target(fetch, check.get("url", ""))
        ok = st in (301, 308) and loc.rstrip("/") == check.get("to", "").rstrip("/")
        return ok, f"{check.get('url')} answers {st} {loc}".strip()
    if kind == "fresh_within":
        st, body, headers = fetch(urljoin(site, path))
        if st != 200:
            return False, f"HTTP {st}"
        rst, rbody, _ = fetch(urljoin(site, "/robots.txt"))
        lastmod = sitemap_entries(site, fetch, rbody if rst == 200 else "")[0].get(path)
        dates = page_dates(page_facts(body), headers, lastmod, _dt.date.today())
        if not dates:
            return False, "the page states no date (UNKNOWN)"
        age = (_dt.date.today() - max(dates)).days
        return age <= int(check.get("days", 365)), f"newest date {max(dates).isoformat()} ({age} days)"
    if kind == "protected":
        st = fetch(urljoin(site, path))[0]
        return st not in (0, 200), f"HTTP {st or 'no answer'}"
    if kind == "lastmod_varied":
        st, body, _ = fetch(urljoin(site, "/robots.txt"))
        entries, _ = sitemap_entries(site, fetch, body if st == 200 else "")
        vals = [v for v in entries.values() if v]
        ok = not (len(entries) > 5 and len(vals) == len(entries) and len(set(vals)) == 1)
        return ok, f"{len(set(vals))} distinct lastmod value(s) over {len(entries)} URLs"
    return False, f"unknown check {kind!r}"


__all__ = ["technical_audit", "run_check", "crawler_access", "structured_data", "sitemap_entries", "SEARCH_CRAWLERS",
           "TRAINING_CRAWLERS", "CHECK_KINDS", "UNKNOWN"]
