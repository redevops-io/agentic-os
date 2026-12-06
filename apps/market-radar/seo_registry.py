"""The registry of the company's own sites (``own_sites.yaml``): which domains Market Intelligence audits, and per domain its
positioning, target queries, competitors, content inventory, repository and baseline.

``validate`` is strict on purpose. The registry decides where draft pull requests are opened and which numbers later count as a
baseline, so a malformed entry is refused rather than half-read:

* a domain's origin is ``https://<domain>``, its sitemap is on that host, its repository is ``owner/name``;
* a competitor names a URL on another host, the reason it is a competitor and the date its page was read;
* a baseline field is the string ``UNKNOWN`` or ``{value, measured_on, source}``; a bare number is refused, so nothing in the
  registry is a measurement without saying where it came from.
"""
from __future__ import annotations

import datetime as _dt
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import yaml

UNKNOWN = "UNKNOWN"
SCHEMA_VERSION = 1
DEFAULT_PATH = Path(__file__).with_name("own_sites.yaml")
BASELINE_FIELDS = (
    "pages_in_sitemap", "pages_indexable", "technical_findings", "structured_data_errors", "broken_internal_links",
    "search_crawlers_blocked", "search_console_clicks_28d", "search_console_impressions_28d", "indexed_pages",
    "ai_search_citations", "visitors_30d", "conversions_30d",
)
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RegistryError(ValueError):
    """The registry is not valid; ``problems`` lists every reason."""

    def __init__(self, problems: List[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def is_unknown(v: Any) -> bool:
    return isinstance(v, str) and v.strip().upper() == UNKNOWN


def _valid_date(s: Any) -> bool:
    if not isinstance(s, str) or not _DATE.match(s):
        return False
    try:
        _dt.date.fromisoformat(s)
        return True
    except ValueError:
        return False


def baseline_problems(where: str, baseline: Any) -> List[str]:
    if not isinstance(baseline, dict):
        return [f"{where}: baseline must be a mapping"]
    out = []
    for k in BASELINE_FIELDS:
        if k not in baseline:
            out.append(f"{where}: baseline.{k} is missing (write UNKNOWN until it is measured)")
    for k, v in baseline.items():
        if k not in BASELINE_FIELDS:
            out.append(f"{where}: baseline.{k} is not a known field")
        elif is_unknown(v):
            continue
        elif isinstance(v, dict):
            if "value" not in v or v.get("value") is None or isinstance(v.get("value"), bool) or not isinstance(v.get("value"), (int, float)):
                out.append(f"{where}: baseline.{k}.value must be a number (or write UNKNOWN)")
            if not _valid_date(v.get("measured_on")):
                out.append(f"{where}: baseline.{k}.measured_on must be a date YYYY-MM-DD")
            if not isinstance(v.get("source"), str) or not v["source"].strip():
                out.append(f"{where}: baseline.{k}.source must say where the value came from")
        else:
            out.append(f"{where}: baseline.{k} must be UNKNOWN or {{value, measured_on, source}}, not {type(v).__name__}")
    return out


def validate(doc: Any) -> Dict[str, Any]:
    """The registry when it is valid; ``RegistryError`` naming every problem otherwise."""
    p: List[str] = []
    if not isinstance(doc, dict):
        raise RegistryError(["the registry must be a mapping"])
    if doc.get("schema_version") != SCHEMA_VERSION:
        p.append(f"schema_version must be {SCHEMA_VERSION}")
    if not isinstance(doc.get("registry_version"), str) or not doc["registry_version"].strip():
        p.append("registry_version is required (bump it with every change)")
    defaults = doc.get("defaults") or {}
    if not isinstance(defaults, dict):
        p.append("defaults must be a mapping")
        defaults = {}
    for k in ("freshness_days", "max_pages", "max_link_checks"):
        if k in defaults and (not isinstance(defaults[k], int) or isinstance(defaults[k], bool) or defaults[k] < 1):
            p.append(f"defaults.{k} must be a positive integer")
    domains = doc.get("domains")
    if not isinstance(domains, list) or not domains:
        p.append("domains must be a non-empty list")
        domains = []
    seen = set()
    for i, d in enumerate(domains):
        where = f"domains[{i}]"
        if not isinstance(d, dict):
            p.append(f"{where} must be a mapping"); continue
        name = d.get("domain")
        if not isinstance(name, str) or not _DOMAIN.match(name):
            p.append(f"{where}.domain must be a lower-case host name"); continue
        where = name
        if name in seen:
            p.append(f"{where}: listed twice")
        seen.add(name)
        if d.get("origin") != f"https://{name}":
            p.append(f"{where}: origin must be https://{name}")
        if not isinstance(d.get("repo"), str) or not _REPO.match(d["repo"]):
            p.append(f"{where}: repo must be owner/name")
        if not isinstance(d.get("base_branch"), str) or not d["base_branch"].strip():
            p.append(f"{where}: base_branch is required")
        if not isinstance(d.get("positioning"), str) or len(d["positioning"].strip()) < 20:
            p.append(f"{where}: positioning must say what the site is (at least 20 characters)")
        q = d.get("target_queries")
        if not isinstance(q, list) or not q or not all(isinstance(x, str) and x.strip() for x in q):
            p.append(f"{where}: target_queries must be a non-empty list of strings")
        elif len({x.strip().lower() for x in q}) != len(q):
            p.append(f"{where}: target_queries has duplicates")
        comps = d.get("competitors")
        if not isinstance(comps, list):
            p.append(f"{where}: competitors must be a list (empty when none is verified)")
            comps = []
        for j, c in enumerate(comps):
            cw = f"{where}: competitors[{j}]"
            if not isinstance(c, dict):
                p.append(f"{cw} must be a mapping"); continue
            if not isinstance(c.get("name"), str) or not c["name"].strip():
                p.append(f"{cw}.name is required")
            u = urlsplit(str(c.get("url") or ""))
            if u.scheme != "https" or not u.hostname:
                p.append(f"{cw}.url must be an https URL")
            elif u.hostname == name or u.hostname.endswith("." + name):
                p.append(f"{cw}.url is on the site itself")
            if not isinstance(c.get("basis"), str) or len(c["basis"].strip()) < 10:
                p.append(f"{cw}.basis must say why it is a competitor and where that was read")
            if not _valid_date(c.get("verified_on")):
                p.append(f"{cw}.verified_on must be the date its page was read (YYYY-MM-DD)")
        inv = d.get("content_inventory")
        sm = urlsplit(str((inv or {}).get("sitemap_url") or "")) if isinstance(inv, dict) else None
        if sm is None or sm.scheme != "https" or sm.hostname != name or not sm.path.endswith(".xml"):
            p.append(f"{where}: content_inventory.sitemap_url must be an https .xml URL on {name}")
        pp = d.get("private_paths", [])
        if not isinstance(pp, list) or not all(isinstance(x, str) and x.startswith("/") for x in pp):
            p.append(f"{where}: private_paths must be a list of paths starting with /")
        p += baseline_problems(where, d.get("baseline"))
    if p:
        raise RegistryError(p)
    return doc


def load(path: Optional[Path] = None) -> Dict[str, Any]:
    with open(path or DEFAULT_PATH, encoding="utf-8") as f:
        return validate(yaml.safe_load(f))


def domain(registry: Dict[str, Any], name: str) -> Dict[str, Any]:
    """One domain's entry with the registry defaults filled in."""
    for d in registry["domains"]:
        if d["domain"] == name:
            out = dict(registry.get("defaults") or {})
            out.update(d)
            return out
    raise KeyError(name)


def origins(registry: Dict[str, Any]) -> str:
    """The value for ``AGENTIC_OS_MARKET_SITES`` (governed_writes/market.py), so agents may research exactly these sites."""
    return ",".join(d["origin"] for d in registry["domains"])


__all__ = ["UNKNOWN", "BASELINE_FIELDS", "RegistryError", "validate", "load", "domain", "origins", "is_unknown", "baseline_problems"]
