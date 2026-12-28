"""agentic-compliance core — the pure OpenSCAP parser + agentic actions.

No web framework, no context-runtime: just stdlib (XML parsing) over the REAL oscap
XCCDF results file. This is the layer the FastAPI app renders from AND the Mission
Runtime operator invokes, so the capability handlers can be tested against a fixture
results file without booting the whole console.

`explain(body, blurb=...)` takes an optional narration callback — the LLM rewrite lives
in `app.py` (context-runtime), keeping this module dependency-light and deterministic.
The results/report/scan-script paths are module globals so a test can point them at a
fixture.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

from agentic_os.mission.operator_sdk import pending_approval
from agentic_os.secrets.operator_env import DOCKER_NAMES, NETWORK_NAMES, OperatorCredentialError, operator_environment
from typing import Callable
from agentic_os.app_kit.app_env import app_settings

# ── config (env; seed.py writes agents/compliance/.env) ──────────────────────
# Idempotent .env load so this module is self-sufficient when imported by the operator
# (i.e. without the FastAPI app having run its own loader first).
HERE = Path(__file__).resolve().parent
# The app's own settings file (seed.py writes it), read without exporting its credentials: they stay in this
# process's memory for this app's code (SETTINGS.get); other settings are set in os.environ when it lacks them
# (agentic_os.app_kit.app_env).
_ENV_FILE = HERE / ".env"
SETTINGS = app_settings(_ENV_FILE.parent)

SCAP_RESULTS = Path(os.environ.get("SCAP_RESULTS", str(HERE / "results" / "scan-results.xml")))
SCAP_REPORT = Path(os.environ.get("SCAP_REPORT", str(HERE / "results" / "report.html")))
SCAP_PROFILE = os.environ.get(
    "SCAP_PROFILE", "xccdf_org.ssgproject.content_profile_cis_level1_server"
)
# The scanner entrypoint _scan shells out to (a re-scan re-runs the real oscap tool).
# A module global so a test can point it at a nonexistent path to skip the subprocess.
SCAP_SCAN_SCRIPT = HERE / "scan.sh"

# Append-only evidence ledger (JSONL) — the onboarding consent record lands here as
# tamper-evident audit evidence. A module global so a test can point it at a tmp file.
CONSENT_LEDGER = Path(os.environ.get("COMPLIANCE_CONSENT_LEDGER", str(HERE / "evidence" / "consent-ledger.jsonl")))

XCCDF = "{http://checklists.nist.gov/xccdf/1.2}"

TENANT = "Meridian Wealth Management"
SUBTITLE = (
    "Continuous control monitoring on a real OpenSCAP core — CIS Ubuntu 22.04 benchmark evaluated against a "
    "reference container image (ubuntu:22.04), not a live host, with a human in the loop before any fix is applied."
)
# Where scan.sh records what a scan actually evaluated (container image vs. host).
SCAP_TARGET_FILE = Path(os.environ.get("SCAP_TARGET_FILE", str(HERE / "results" / "scan-target.json")))


def scan_target() -> dict:
    """What the cached results actually evaluated: a container image (host_scanned=False) or the host."""
    try:
        t = json.loads(Path(SCAP_TARGET_FILE).read_text())
        if isinstance(t, dict) and "target" in t:
            return t
    except (OSError, ValueError):
        pass
    return {"target": "unknown", "host_scanned": False,
            "note": "scan target not recorded; do not assume the host was scanned"}


def _ssg_verification(t: dict) -> dict:
    """Which SSG source the datastream came from and whether its tarball hash was verified (recorded by scan.sh)."""
    return {"version": t.get("ssg_version", "unknown"), "tarball_sha256": t.get("ssg_tarball_sha256"),
            "hash_status": t.get("ssg_hash_status", "unknown")}


def _target_phrase(t: dict) -> str:
    if t.get("target") == "host":
        return f"host {t.get('hostname', '')}".strip()
    if t.get("target") == "container-image":
        return f"container-image {t.get('image', '')} (NOT the host)"
    return "unrecorded target (not assumed to be the host)"
# The framework the scanned profile maps to (shown as the primary framework card).
FRAMEWORK = "CIS Ubuntu Linux 22.04 LTS — Level 1 Server"

# SME compliance items layered in for the wealth-management (RIA) context
# (regulatory registration / insurance expiry).
# These sit alongside the REAL OpenSCAP technical controls in the failing/expiring queue.
SME_ITEMS = [
    {"item": "State RIA registration", "kind": "license", "status": "ACTIVE", "expires": "2027-03-01"},
    {"item": "Errors & Omissions insurance", "kind": "insurance", "status": "ACTIVE", "expires": "2026-09-08"},
    {"item": "Cyber liability insurance", "kind": "insurance", "status": "ACTIVE", "expires": "2026-12-15"},
    {"item": "Fidelity bond", "kind": "insurance", "status": "ACTIVE", "expires": "2027-01-20"},
]


# --- OpenSCAP results parsing (the REAL core data) ---------------------------
def scap_connected() -> bool:
    """True iff a real oscap results file is present and non-empty."""
    try:
        return SCAP_RESULTS.exists() and SCAP_RESULTS.stat().st_size > 0
    except Exception:
        return False


def _clean(el) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


# Parsed-content cache keyed off the results file mtime, so a fresh scan invalidates it.
_PARSE_CACHE: dict = {"mtime": None, "rules": None, "results": None}


def _parse_scap() -> tuple[dict, list[dict]]:
    """Parse the real XCCDF results file.

    Returns (rules_by_id, results) where:
      rules_by_id[id] = {id,title,description,rationale,fix,severity}
      results = [{id,title,result,severity}, ...] in benchmark order.
    The embedded <Benchmark> carries the Rule definitions (titles/descriptions/fixes);
    the <TestResult> carries the per-rule pass/fail/notapplicable outcomes.
    """
    mtime = SCAP_RESULTS.stat().st_mtime if scap_connected() else None
    if _PARSE_CACHE["mtime"] == mtime and _PARSE_CACHE["rules"] is not None:
        return _PARSE_CACHE["rules"], _PARSE_CACHE["results"]

    rules: dict[str, dict] = {}
    results: list[dict] = []
    if mtime is not None:
        root = ET.parse(SCAP_RESULTS).getroot()
        for rule in root.iter(XCCDF + "Rule"):
            rid = rule.get("id")
            if not rid:
                continue
            fix = rule.find(XCCDF + "fix")
            rules[rid] = {
                "id": rid,
                "title": _clean(rule.find(XCCDF + "title")),
                "description": _clean(rule.find(XCCDF + "description")),
                "rationale": _clean(rule.find(XCCDF + "rationale")),
                "fix": _clean(fix),
                "severity": rule.get("severity", "unknown"),
            }
        for rr in root.iter(XCCDF + "rule-result"):
            res_el = rr.find(XCCDF + "result")
            rid = rr.get("idref")
            meta = rules.get(rid, {})
            results.append({
                "id": rid,
                "title": meta.get("title") or _short_id(rid),
                "result": res_el.text if res_el is not None else "unknown",
                "severity": rr.get("severity") or meta.get("severity", "unknown"),
            })

    _PARSE_CACHE.update(mtime=mtime, rules=rules, results=results)
    return rules, results


def _short_id(rid: str) -> str:
    """Human-ish short name from a long XCCDF rule id."""
    if not rid:
        return "—"
    return rid.split("content_rule_")[-1] if "content_rule_" in rid else rid


# --- activity (KPIs + framework view + failing queue), cached briefly --------
_CACHE: dict = {"ts": 0.0, "data": None}
_CACHE_TTL = 15.0

_SEV_ORDER = {"high": 0, "medium": 1, "low": 2, "unknown": 3}


def _days_until(iso: str) -> int | None:
    try:
        y, m, d = (int(x) for x in iso[:10].split("-"))
        return (date(y, m, d) - date.today()).days
    except Exception:
        return None


def _sme_rows() -> list[dict]:
    rows = []
    for it in SME_ITEMS:
        days = _days_until(it["expires"])
        expiring = days is not None and days <= 90
        rows.append({
            "item": it["item"],
            "kind": it["kind"],
            "status": ("EXPIRING" if expiring else it["status"]),
            "expires": it["expires"],
            "days": days,
            "expiring": expiring,
        })
    return rows


def fetch_activity(force: bool = False) -> dict:
    """Parse REAL OpenSCAP results and compute the compliance KPIs the dashboard renders."""
    now = time.time()
    if not force and _CACHE["data"] is not None and now - _CACHE["ts"] < _CACHE_TTL:
        return _CACHE["data"]

    connected = scap_connected()
    rules, results = _parse_scap()

    passing = sum(1 for r in results if r["result"] == "pass")
    failing = sum(1 for r in results if r["result"] == "fail")
    notapplicable = sum(1 for r in results if r["result"] == "notapplicable")
    scored = passing + failing
    pass_rate = round(100 * passing / scored) if scored else 0

    # Top failing rules by severity (high -> low), then title.
    fails = [r for r in results if r["result"] == "fail"]
    fails.sort(key=lambda r: (_SEV_ORDER.get((r["severity"] or "unknown").lower(), 3), r["title"]))

    sme = _sme_rows()
    sme_open = [s for s in sme if s["expiring"]]

    # Open findings = failing technical controls + expiring SME items.
    open_findings = failing + len(sme_open)

    framework_pct = pass_rate  # the scanned profile IS the primary framework here.

    data = {
        "tenant": TENANT,
        "core": "openscap",
        "connected": connected,
        "profile": SCAP_PROFILE,
        "framework": FRAMEWORK,
        "report_url": "/report",
        "kpis": [
            {"label": "Control pass rate", "value": f"{pass_rate}%", "note": f"{scored} scored controls"},
            {"label": "Passing controls", "value": str(passing), "note": "CIS rules met"},
            {"label": "Failing controls", "value": str(failing), "note": "need remediation"},
            {"label": "Open findings", "value": str(open_findings),
             "note": f"{failing} technical · {len(sme_open)} license/insurance"},
        ],
        "frameworks": [
            {"name": FRAMEWORK, "pct": framework_pct, "passing": passing, "failing": failing,
             "notapplicable": notapplicable},
        ],
        "failing": [
            {"id": r["id"], "short": _short_id(r["id"]), "title": r["title"], "severity": r["severity"]}
            for r in fails
        ],
        "sme": sme,
        "expiring": sme_open,
        "counts": {
            "pass": passing, "fail": failing, "notapplicable": notapplicable, "scored": scored,
        },
    }
    _CACHE.update(ts=now, data=data)
    return data


# --- agentic actions (deterministic OpenSCAP work) ---------------------------
def scan_rc_ok(rc: int) -> bool:
    """oscap/scan.sh exit status -> was this a valid scan? 0 (all pass) and 2 (findings) only; 1 is an error."""
    return rc in (0, 2)


_SCAN_LOCK = threading.Lock()
#: the settings scan.sh reads (none is a credential)
_SCAN_SETTINGS = ("DOCKER", "SCAN_MODE", "SCAP_IMAGE", "SCAP_PROFILE", "SSG_HASH_FILE", "SSG_VERSION",
                  "COMPLIANCE_ALLOW_UNPINNED_SSG")


def scan() -> dict:
    """Re-run the REAL oscap scan via scan.sh, then return the updated pass rate.

    Deterministic: shells out to the same scanner used by the seed. Long-running, so
    it's the explicit, on-demand action (the dashboard otherwise reads the cached file).
    If the scan script is absent, this degrades to re-reading the current results file.
    """
    script = SCAP_SCAN_SCRIPT
    summary = "Re-ran the OpenSCAP scan."
    rc = None
    if script.exists():
        if not _SCAN_LOCK.acquire(blocking=False):      # single-flight: a concurrent run would clobber the results
            return {"status": "error", "action": "scan", "rc": None,
                    "summary": "a scan is already running", "error": "scan already in progress"}
        try:
            # the scanner gets the allowlist, its own settings, the docker daemon's address, and only the credentials
            # AGENTIC_OS_COMPLIANCE_CREDENTIALS names (agentic_os.secrets.operator_env)
            try:
                env = operator_environment("COMPLIANCE", settings=_SCAN_SETTINGS + NETWORK_NAMES,
                                           extra={n: os.environ[n] for n in DOCKER_NAMES if os.environ.get(n)})
            except OperatorCredentialError as e:
                return {"status": "error", "action": "scan", "rc": None, "summary": "the scan was not run", "error": str(e)}
            proc = subprocess.run(
                ["bash", str(script)], capture_output=True, text=True, timeout=600, env=env
            )
        finally:
            _SCAN_LOCK.release()
        rc = proc.returncode
        # oscap exit codes: 0 = pass, 2 = valid scan with failing rules; 1 = ERROR; anything else = error.
        if not scan_rc_ok(rc):
            return {"status": "error", "action": "scan", "rc": rc,
                    "summary": "oscap scan failed", "stderr": proc.stderr[-800:]}
    data = fetch_activity(force=True)
    c = data["counts"]
    return {
        "status": "done",
        "action": "scan",
        "rc": rc,
        "target": scan_target(),
        "ssg": _ssg_verification(scan_target()),
        "pass_rate": data["kpis"][0]["value"],
        "passing": c["pass"],
        "failing": c["fail"],
        "notapplicable": c["notapplicable"],
        "summary": f"Scan complete — {c['pass']} pass / {c['fail']} fail "
                   f"({data['kpis'][0]['value']} of {c['scored']} scored controls). "
                   f"{summary} Evaluated: {_target_phrase(scan_target())}.",
    }


def _resolve_rule(rule_id: str) -> dict | None:
    """Look up a rule by full id or short suffix from the parsed SCAP content."""
    rules, _ = _parse_scap()
    if rule_id in rules:
        return rules[rule_id]
    # allow short ids like 'accounts_umask_etc_profile'
    for rid, meta in rules.items():
        if rid.endswith(rule_id) or _short_id(rid) == rule_id:
            return meta
    return None


def explain(body: dict, blurb: Callable[[str], str | None] | None = None) -> dict:
    """Plain-English explanation + remediation for a failing rule.

    Deterministic answer is built from the rule's own SCAP description/rationale/fix.
    `blurb` is an optional narration callback (the LLM rewrite lives in app.py); the
    action itself is fully deterministic and works with blurb=None.
    """
    rule_id = body.get("rule_id") or body.get("rule") or ""
    meta = _resolve_rule(rule_id)
    if not meta:
        data = fetch_activity()
        return {
            "status": "error", "action": "explain",
            "error": f"unknown rule '{rule_id}'",
            "hint": "Use a rule id from /api/activity .failing[].id",
            "available": [f["id"] for f in data["failing"]][:10],
        }

    rationale = meta["rationale"] or "This CIS control hardens the server against a known risk."
    fix = meta["fix"] or "Apply the configuration described in the CIS benchmark."
    deterministic = (
        f"Control: {meta['title']}. "
        f"What it checks: {meta['description'] or 'see the CIS benchmark rule.'} "
        f"Why it matters: {rationale} "
        f"How to fix: {fix}"
    )

    reasoning = blurb(
        "You are a compliance engineer for a wealth-management firm's IT. In 3-4 plain-English "
        "sentences (no jargon, no preamble), explain this failing CIS server control to the "
        f"owner and how to fix it. Title: {meta['title']}. Description: {meta['description']}. "
        f"Rationale: {meta['rationale']}. Remediation: {meta['fix']}"
    ) if blurb else None

    out = {
        "status": "done",
        "action": "explain",
        "rule_id": meta["id"],
        "title": meta["title"],
        "severity": meta["severity"],
        "explanation": deterministic,
        "remediation": fix,
        "source": "openscap-content",
    }
    if reasoning:
        out["explanation_llm"] = reasoning
    return out


def _open_ticket(base: str, ticket: dict) -> tuple[str, bool]:
    """Open a remediation ticket through a provider-neutral ticketing connector (POST), then read it back by
    id to verify it exists. Returns (ticket_id, verified)."""
    import httpx
    base = base.rstrip("/")
    with httpx.Client(timeout=10.0) as client:
        r = client.post(base, json={"title": f"[{ticket['severity']}] {ticket['title']}",
                                     "body": ticket["remediation"], "rule_id": ticket["rule_id"]})
        if r.status_code >= 400:
            raise RuntimeError(f"ticketing {r.status_code}: {r.text[:200]}")
        tid = ((r.json() or {}).get("id") or (r.json() or {}).get("ticket_id") or "")
        if not tid:
            return "", False
        rb = client.get(f"{base}/{tid}")
        return str(tid), rb.status_code < 400


def remediate(body: dict) -> dict:
    """Open a remediation TICKET for a failing control — the safe, verifiable first compliance action.

    It NEVER applies a host-level fix or runs a shell command. Applying a host fix is a SEPARATE, explicitly
    gated capability that must require a configured agent, a specific target identity, an allowlisted
    operation, a rollback plan and a postcondition verifier — not this one. Stages the ticket proposal for
    approval (binding the exact rule + remediation); on approval it opens the ticket through a configured
    ticketing connector, else stops at AWAITING_CONNECTOR (a governed recommendation, no change)."""
    rule_id = body.get("rule_id") or body.get("rule") or ""
    meta = _resolve_rule(rule_id)
    if not meta:
        data = fetch_activity()
        return {"status": "error", "action": "open_remediation_ticket", "remediation_staged": False,
                "error": f"unknown rule '{rule_id}'",
                "available": [f["id"] for f in data["failing"]][:10]}
    fix = meta["fix"] or "Apply the CIS-recommended configuration for this control."
    ticket = {"rule_id": meta["id"], "title": meta["title"], "severity": meta["severity"], "remediation": fix}
    provider = SETTINGS.get("COMPLIANCE_TICKETING_URL", "")

    if not body.get("_approval"):
        return {"status": "pending_approval", "action": "open_remediation_ticket", "approval": "policy_change",
                "requires": "human approval", **ticket,
                "summary": f"A remediation TICKET for '{meta['title']}' ({meta['severity']}) is staged for "
                           "approval. The agent opens a ticket — it never applies a host fix itself."}

    if not provider:
        return {"status": "AWAITING_CONNECTOR", "action": "open_remediation_ticket", "approved": True,
                "ticket_opened": False, "remediation_staged": True, "recommendation": ticket,
                "summary": (f"Approved remediation ticket for '{meta['title']}' recorded as a governed "
                            "recommendation. No ticketing connector is configured (set "
                            "COMPLIANCE_TICKETING_URL), so NO ticket was opened and NO host change was made.")}
    try:
        tid, verified = _open_ticket(provider, ticket)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "action": "open_remediation_ticket", "approved": True,
                "ticket_opened": False, "remediation_staged": False, "error": str(e), **ticket,
                "summary": f"Approved but ticket NOT opened: {e}"}
    return {"status": "done" if verified else "error", "action": "open_remediation_ticket", "approved": True,
            "ticket_opened": bool(tid), "remediation_staged": bool(tid), "ticket_id": tid, "verified": verified, **ticket,
            "summary": (f"Remediation ticket {tid} opened for '{meta['title']}'" +
                        (" and verified by read-back." if verified else " but read-back verification FAILED."))}


def _consent_id(customer: str, subscription: str) -> str:
    """Deterministic consent id from (customer, subscription) — stable across re-files."""
    seed = f"{customer}|{subscription}".encode("utf-8")
    return "consent-" + hashlib.sha256(seed).hexdigest()[:16]


# --- tamper-evident consent ledger -------------------------------------------
# Each entry carries timestamp, prev_hash and entry_hash = sha256(canonical JSON of the entry without
# entry_hash). Editing, deleting or reordering any entry breaks the chain; verify_chain() reports where.
# Unhashed lines written before chaining existed ("legacy") are tolerated only as a prefix; the first chained
# entry commits to the hash of the last legacy line.
GENESIS_HASH = "0" * 64


def _canon(rec: dict) -> bytes:
    body = {k: v for k, v in rec.items() if k != "entry_hash"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def _entry_hash(rec: dict) -> str:
    return hashlib.sha256(_canon(rec)).hexdigest()


class _ledger_lock:
    """Exclusive inter-process lock on a sidecar file: fcntl.flock on POSIX, msvcrt.locking on Windows."""

    def __init__(self, ledger: Path):
        self.path = Path(str(ledger) + ".lock")

    def __enter__(self):
        self.fh = open(self.path, "a+b")
        try:
            import fcntl
            fcntl.flock(self.fh, fcntl.LOCK_EX)
            self._unlock = lambda: fcntl.flock(self.fh, fcntl.LOCK_UN)
        except ImportError:  # Windows
            import msvcrt
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_LOCK, 1)
            self._unlock = lambda: (self.fh.seek(0), msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1))
        return self

    def __exit__(self, *exc):
        try:
            self._unlock()
        finally:
            self.fh.close()


def _read_ledger(ledger: Path) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    if ledger.exists():
        for line in ledger.read_text().splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                rec = {"_corrupt": True}
            out.append((line, rec))
    return out


def _append_chained(ledger: Path, record: dict, entries: list[tuple[str, dict]]) -> dict:
    if entries:
        last_line, last = entries[-1]
        prev = last.get("entry_hash") or hashlib.sha256(last_line.strip().encode()).hexdigest()
    else:
        prev = GENESIS_HASH
    rec = {**record, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "prev_hash": prev}
    rec["entry_hash"] = _entry_hash(rec)
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return rec


def verify_chain(ledger: Path | None = None) -> dict:
    """Verify the consent ledger's hash chain. Returns {ok, entries, legacy, error?, broken_at?}."""
    entries = _read_ledger(Path(ledger or CONSENT_LEDGER))
    prev, legacy, chained = GENESIS_HASH, 0, 0
    for i, (line, rec) in enumerate(entries):
        if "entry_hash" not in rec:
            if chained:
                return {"ok": False, "entries": len(entries), "legacy": legacy, "broken_at": i,
                        "error": "unhashed entry after chained entries"}
            legacy += 1
            prev = hashlib.sha256(line.strip().encode()).hexdigest()
            continue
        if rec.get("prev_hash") != prev:
            return {"ok": False, "entries": len(entries), "legacy": legacy, "broken_at": i,
                    "error": "prev_hash mismatch (entry removed, reordered or inserted)"}
        if _entry_hash(rec) != rec["entry_hash"]:
            return {"ok": False, "entries": len(entries), "legacy": legacy, "broken_at": i,
                    "error": "entry_hash mismatch (entry modified)"}
        prev = rec["entry_hash"]
        chained += 1
    return {"ok": True, "entries": len(entries), "legacy": legacy}


def file_consent(body: dict) -> dict:
    """Append the customer's consent/GDPR record to the append-only evidence ledger.

    The onboarding mission's human gate: filing a consent record is side-effecting audit
    evidence, so the operator declares approval_required=True. There is no OpenSCAP call —
    instead one JSON line is appended to CONSENT_LEDGER, a tamper-evident JSONL audit file.

    Idempotent: the consent_id is a deterministic hash of (customer, subscription), and a
    re-file for the same pair is a no-op (we scan the ledger and skip the duplicate append),
    so the audit trail carries exactly one consent record per customer/subscription.
    """
    customer = body.get("customer") or "unknown"
    subscription = body.get("subscription") or "default"
    if not body.get("_approval"):             # gate in CORE: every caller (operator, route, console) is covered
        return pending_approval("compliance.file_consent", customer=customer, subscription=subscription,
                                consent_filed=False)
    consent_id = _consent_id(customer, subscription)

    ledger = Path(CONSENT_LEDGER)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with _ledger_lock(ledger):
        entries = _read_ledger(ledger)
        if not any(rec.get("consent_id") == consent_id for _, rec in entries):
            record = {
                "kind": "consent",
                "customer": customer,
                "subscription": subscription,
                "consent_id": consent_id,
                "filed": True,
            }
            _append_chained(ledger, record, entries)

    return {
        "status": "done",
        "action": "file_consent",
        "consent_filed": True,
        "consent_id": consent_id,
    }
