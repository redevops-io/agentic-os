"""agentic-crm core — the pure ERPNext-CRM REST client + agentic actions.

No web framework, no context-runtime: just stdlib + httpx against a real ERPNext CRM
core (Lead / Opportunity / Customer doctypes). This is the layer the FastAPI app renders
from AND the Mission Runtime operator invokes, so the capability handlers can be tested
against a fake ERPNext without booting the whole console.

`qualify` (a Lead status change) is approval-gated inside this module. The LLM only NARRATES here — every action is deterministic ERPNext REST work. The brain
lives in `app.py` (context-runtime) and is injected as an optional `llm` callback
(`llm(prompt, max_tokens) -> str | None`); the actions all work with `llm=None`.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Callable

import httpx

from agentic_os.mission.operator_sdk import pending_approval
from agentic_os.secrets.bootstrap import managed_secret as _managed_secret   # the managed secret is never in os.environ

# ── config (env; seed.py writes agents/agentic-crm/.env) ─────────────────────
# Idempotent .env load so this module is self-sufficient when imported by the operator
# (i.e. without the FastAPI app having run its own loader first).
_ENV_FILE = Path(__file__).resolve().parent / ".env"
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

ERPNEXT_URL = os.environ.get("ERPNEXT_URL", "http://localhost:8092").rstrip("/")
ERPNEXT_API_KEY = os.environ.get("ERPNEXT_API_KEY", "")
ERPNEXT_API_SECRET = os.environ.get("ERPNEXT_API_SECRET", "")
ERPNEXT_FRONT_URL = os.environ.get("ERPNEXT_FRONT_URL", "http://localhost:8092").rstrip("/")

TENANT = os.environ.get("CRM_TENANT", "Meridian Wealth Management")
SUBTITLE = ("Sales pipeline that scores, researches, drafts outreach, and answers questions "
            "on a real ERPNext CRM core — a human sends any outreach before it reaches a prospect.")

# `llm(prompt, max_tokens) -> str | None` — the optional narration callback.
LLM = Callable[..., "str | None"]


# ── operator gate (route level) ──────────────────────────────────────────────
# The side-effecting core actions below STAGE (pending_approval, executed False) unless the input carries a
# runtime-delivered ``_approval``. The unauthenticated HTTP routes strip any caller-supplied ``_approval*`` and
# only INJECT one server-side when the request carries the valid operator Basic credential (env
# OPERATOR_BASIC_AUTH, or OUTREACH_BASIC_AUTH, as ``user:pass``). Unset/malformed credential => nobody is the
# operator (fail closed). LLM / console tool calls never pass through here, so they can never be approved.
def _operator_credential() -> str:
    combo = os.environ.get("OPERATOR_BASIC_AUTH") or _managed_secret("OUTREACH_BASIC_AUTH")
    user, sep, pw = combo.partition(":")
    return combo if (sep and user and pw) else ""


def _ctx_marker() -> "dict | None":
    """The marker this request earned from an authenticated context via the route-authorization layer (never the body)."""
    from agentic_os.app_kit.route_authz import current_marker
    return current_marker()


def operator_approval(authorization: "str | None") -> "dict | None":
    """The ``_approval`` marker for a request whose ``Authorization`` header is the valid operator Basic
    credential, else None (unauthenticated / wrong credential / no credential configured)."""
    expected = _operator_credential()
    if not expected or not authorization or authorization[:6].lower() != "basic ":
        return _ctx_marker()
    try:
        got = base64.b64decode(authorization[6:].strip(), validate=True).decode("utf-8")
    except Exception:  # noqa: BLE001
        return _ctx_marker()
    if hmac.compare_digest(got.encode("utf-8"), expected.encode("utf-8")):
        return {"approved": True, "by": "operator-basic"}
    return _ctx_marker()


def with_operator_approval(body: dict, authorization: "str | None") -> dict:
    """``body`` plus the operator marker when (and only when) the credential is valid."""
    appr = operator_approval(authorization)
    return {**body, "_approval": appr} if appr else body


# ── ERPNext REST client ──────────────────────────────────────────────────────
def _headers() -> dict:
    return {"Authorization": f"token {ERPNEXT_API_KEY}:{ERPNEXT_API_SECRET}",
            "Content-Type": "application/json"}


def erp_connected() -> bool:
    try:
        r = httpx.get(f"{ERPNEXT_URL}/api/resource/Lead", headers=_headers(),
                      params={"limit_page_length": 1}, timeout=4.0)
        return r.status_code == 200
    except Exception:
        return False


def _list(doctype: str, fields: list[str], filters: list | None = None) -> list[dict]:
    """List a doctype with the given fields (all rows; ERPNext caps at limit_page_length=0)."""
    params = {"fields": json.dumps(fields), "limit_page_length": 0}
    if filters:
        params["filters"] = json.dumps(filters)
    path = "/api/resource/" + urllib.parse.quote(doctype)
    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.get(ERPNEXT_URL + path, headers=_headers(), params=params)
            r.raise_for_status()
            return r.json().get("data", [])
    except Exception:
        # A single invalid fieldname 417s the whole query (ERPNext field names vary
        # by version). Degrade to name-only so counts never silently read as zero.
        if fields != ["name"]:
            return _list(doctype, ["name"], filters)
        return []


def _get_doc(doctype: str, name: str) -> dict | None:
    path = "/api/resource/" + urllib.parse.quote(doctype) + "/" + urllib.parse.quote(name)
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.get(ERPNEXT_URL + path, headers=_headers())
            if r.status_code == 200:
                return r.json().get("data")
    except Exception:
        pass
    return None


def _add_comment(doctype: str, name: str, text: str) -> bool:
    """Attach an auditable Comment to a CRM record (where agent output lands)."""
    body = {"reference_doctype": doctype, "reference_name": name,
            "content": text, "comment_type": "Comment", "comment_email": "agentic-crm",
            "comment_by": "agentic-crm"}
    try:
        with httpx.Client(timeout=12.0) as client:
            r = client.post(ERPNEXT_URL + "/api/resource/Comment", headers=_headers(),
                            json=body)
            return r.status_code in (200, 201)
    except Exception:
        return False


def _set_field(doctype: str, name: str, field: str, value) -> bool:
    path = "/api/resource/" + urllib.parse.quote(doctype) + "/" + urllib.parse.quote(name)
    try:
        with httpx.Client(timeout=12.0) as client:
            r = client.put(ERPNEXT_URL + path, headers=_headers(), json={field: value})
            return r.status_code in (200, 201)
    except Exception:
        return False


# ── live pipeline data + KPIs (cached briefly) ───────────────────────────────
_CACHE: dict = {"ts": 0.0, "data": None}
_CACHE_TTL = 15.0


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def fetch_activity(force: bool = False) -> dict:
    """Pull REAL ERPNext CRM data and compute the pipeline KPIs the dashboard renders."""
    now = time.time()
    if not force and _CACHE["data"] is not None and now - _CACHE["ts"] < _CACHE_TTL:
        return _CACHE["data"]

    connected = erp_connected()
    leads = _list("Lead", ["name", "lead_name", "company_name", "status",
                           "email_id", "creation"]) if connected else []
    opps = _list("Opportunity", ["name", "party_name", "customer_name", "status",
                                 "opportunity_amount", "sales_stage", "creation"]) if connected else []
    customers = _list("Customer", ["name"]) if connected else []

    # Lead funnel by status
    lead_status: dict[str, int] = {}
    for l in leads:
        lead_status[l.get("status") or "Open"] = lead_status.get(l.get("status") or "Open", 0) + 1

    # Opportunity pipeline by stage + value
    open_opps = [o for o in opps if (o.get("status") or "") not in ("Closed", "Lost", "Converted")]
    pipeline_value = round(sum(_f(o.get("opportunity_amount")) for o in open_opps), 2)
    stage_val: dict[str, float] = {}
    for o in open_opps:
        st = o.get("sales_stage") or "Prospecting"
        stage_val[st] = stage_val.get(st, 0.0) + _f(o.get("opportunity_amount"))
    won = sum(1 for o in opps if (o.get("status") or "") in ("Converted", "Closed"))
    lost = sum(1 for o in opps if (o.get("status") or "") == "Lost")
    win_rate = round(100 * won / (won + lost)) if (won + lost) else 0

    stage_total = sum(stage_val.values()) or 1.0
    stages = [{"label": k, "pct": int(round(100 * v / stage_total)), "value": round(v, 0)}
              for k, v in sorted(stage_val.items(), key=lambda kv: kv[1], reverse=True)]

    # Lead queue: open leads, newest first — the agent's work list
    open_leads = sorted([l for l in leads if (l.get("status") or "Open") in ("Open", "Lead", "Replied")],
                        key=lambda l: l.get("creation") or "", reverse=True)
    queue = [{"name": l.get("name"), "lead": l.get("lead_name") or l.get("company_name") or "—",
              "company": l.get("company_name") or "—", "status": l.get("status") or "Open",
              "source": l.get("source") or "—", "email": l.get("email_id") or "—"}
             for l in open_leads[:25]]

    data = {
        "tenant": TENANT, "core": "erpnext-crm", "connected": connected,
        "front_url": ERPNEXT_FRONT_URL,
        "kpis": [
            {"label": "Open leads", "value": str(sum(lead_status.get(s, 0) for s in ("Open", "Lead", "Replied"))),
             "note": f"{len(leads)} total leads"},
            {"label": "Open pipeline", "value": f"${pipeline_value:,.0f}",
             "note": f"{len(open_opps)} open opportunities"},
            {"label": "Win rate", "value": f"{win_rate}%", "note": f"{won} won · {lost} lost"},
            {"label": "Customers", "value": str(len(customers)), "note": "converted accounts"},
        ],
        "stages": stages, "queue": queue,
        "counts": {"leads": len(leads), "opps": len(opps), "customers": len(customers)},
    }
    _CACHE.update(ts=now, data=data)
    return data


# ── LLM-context builders (pure string work over known lead fields) ────────────
def _lead_brief(lead: dict) -> str:
    return (f"Lead: {lead.get('lead_name') or '—'} | Company: {lead.get('company_name') or '—'} | "
            f"Status: {lead.get('status') or '—'} | Source: {lead.get('source') or '—'} | "
            f"Email: {lead.get('email_id') or '—'} | Title: {lead.get('designation') or '—'} | "
            f"Industry: {lead.get('industry') or '—'} | Territory: {lead.get('territory') or '—'} | "
            f"Notes: {(lead.get('notes') or lead.get('lead_owner') or '')[:300]}")


def _research_signals(lead: dict) -> str:
    """Pull buying-signal / firmographic context. Uses DEERFLOW_URL when set (real web
    research); otherwise reasons over the known lead fields. Returns a short context block."""
    deer = os.environ.get("DEERFLOW_URL")
    company = lead.get("company_name") or lead.get("lead_name") or ""
    if deer and company:
        try:
            r = httpx.post(deer.rstrip("/") + "/api/research",
                           json={"query": f"firmographics + recent buying signals (funding, hiring, "
                                          f"product launches, leadership changes) for {company}"},
                           timeout=60.0)
            if r.status_code == 200:
                return (r.json().get("summary") or "")[:1200]
        except Exception:
            pass
    return ""  # no external signals — the LLM reasons over known fields only


# ── agentic actions (deterministic ERPNext REST work; LLM only narrates) ──────
def _clamp_score(v) -> int | None:
    """Validate a score: numeric (not bool/NaN/inf), rounded, clamped to an integer 0-100; else None."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return max(0, min(100, int(round(f))))


_SOURCE_POINTS = (("referral", 35), ("partner", 28), ("event", 25), ("webinar", 25), ("conference", 25),
                  ("website", 22), ("inbound", 22), ("campaign", 18), ("social", 15), ("advert", 12),
                  ("cold", 10), ("purchased", 6))


def _size_points(lead: dict) -> int:
    raw = str(lead.get("no_of_employees") or lead.get("employees") or "")
    nums = [int(x) for x in re.findall(r"\d+", raw.replace(",", ""))]
    if not nums:
        return 8
    n = max(nums)
    return 25 if n >= 200 else 20 if n >= 50 else 15 if n >= 11 else 8


def _recency_points(lead: dict) -> int:
    stamp = lead.get("contact_date") or lead.get("last_contacted") or lead.get("modified") or lead.get("creation")
    try:
        dt = datetime.fromisoformat(str(stamp).replace("T", " ")[:19])
    except ValueError:
        return 5
    days = (datetime.now() - dt).days
    return 25 if days <= 7 else 15 if days <= 30 else 8 if days <= 90 else 3


def rule_score(lead: dict) -> dict:
    """Deterministic rule-based lead score (0-100). Documented features, all from fields the app already reads:
      * source (0-35): referral 35 > partner 28 > event/webinar 25 > website/inbound 22 > campaign 18 >
        social 15 > ads 12 > cold 10 > purchased 6; unknown source 10
      * company size (8-25): `no_of_employees` >=200: 25, >=50: 20, >=11: 15, <=10 or unknown: 8
      * response recency (3-25): days since contact_date/modified/creation <=7: 25, <=30: 15, <=90: 8, else 3
        (unparseable: 5)
      * engagement (0-15): lead status Replied/Interested/Opportunity/Quotation/Converted
    """
    src = str(lead.get("source") or "").lower()
    sp = next((pts for key, pts in _SOURCE_POINTS if key in src), 10)
    size, rec = _size_points(lead), _recency_points(lead)
    eng = 15 if str(lead.get("status") or "") in ("Replied", "Interested", "Opportunity", "Quotation",
                                                  "Converted") else 0
    score = _clamp_score(sp + size + rec + eng)
    nxt = ("Book a discovery call now" if score >= 70 else "Send a personalised first touch"
           if score >= 40 else "Nurture; revisit when there is engagement")
    return {"score": score, "rationale": (f"Rule-based: source {src or 'unknown'} +{sp}, company size +{size}, "
                                          f"response recency +{rec}, engagement +{eng}."),
            "next_action": nxt}


def _llm_score(lead: dict, llm: LLM | None) -> dict | None:
    """Ask the LLM for a score; None unless it returned a valid, parseable score."""
    if not llm:
        return None
    out = llm(
        "You are a B2B sales SDR agent. Score this lead 0-100 for fit + likelihood to convert, "
        "and give a 2-3 sentence rationale and the single best next action. "
        "Return STRICT JSON: {\"score\":<int>,\"rationale\":\"...\",\"next_action\":\"...\"}.\n\n"
        + _lead_brief(lead))
    if not out:
        return None
    try:
        parsed = json.loads(out[out.find("{"): out.rfind("}") + 1])
    except Exception:
        return None
    score = _clamp_score(parsed.get("score")) if isinstance(parsed, dict) else None
    if score is None:
        return None
    return {"score": score, "rationale": str(parsed.get("rationale", ""))[:500],
            "next_action": str(parsed.get("next_action", ""))[:300]}


def score_lead(body: dict, llm: LLM | None = None, model: str = "") -> dict:
    """Score a lead 0-100, written back as a Lead Comment + lead_score. Side-effecting (writes to ERPNext).

    ``body["method"]``: "auto" (default) = LLM when it returns a valid score, else the deterministic rules
    (`rule_score`); "llm" = LLM only (status ``llm_unavailable`` and NOTHING written if unavailable/invalid);
    "rules" = rules only. The result and the ERPNext comment are labelled with the method and the actual
    model name (or "rules"). A missing/invalid score is never written.
    """
    name = body.get("lead")
    lead = _get_doc("Lead", name) if name else None
    if not lead:
        return {"status": "error", "error": f"lead {name!r} not found", "action": "score_lead"}
    want = str(body.get("method") or "auto").lower()
    parsed, method = None, "rules"
    if want in ("auto", "llm"):
        parsed = _llm_score(lead, llm)
        if parsed:
            method = "llm"
    if parsed is None:
        if want == "llm":
            return {"status": "llm_unavailable", "action": "score_lead", "lead": name, "method": "llm",
                    "score": None, "written": False,
                    "error": "no LLM available or it returned no valid score; nothing was written "
                             "(use method=auto|rules for the deterministic rule-based score)"}
        parsed = rule_score(lead)
    label = (model or os.environ.get("REDEVOPS_LLM_MODEL") or "llm") if method == "llm" else "rules"
    score = parsed["score"]
    note = (f"🤖 AGENT LEAD SCORE: {score}/100 (method: {method})\n"
            f"Rationale: {parsed.get('rationale','')}\n"
            f"Next action: {parsed.get('next_action','')}\n— agentic-crm ({label})")
    posted = _add_comment("Lead", name, note)
    field_ok = _set_field("Lead", name, "lead_score", score)  # ERPNext stock field
    return {"status": "done" if posted else "partial", "action": "score_lead", "lead": name,
            "score": score, "method": method, "model": label, "rationale": parsed.get("rationale"),
            "next_action": parsed.get("next_action"), "lead_score_written": field_ok,
            "written_to": "Lead comment + lead_score"}


def research(body: dict, llm: LLM | None = None) -> dict:
    """LLM enrichment brief (optionally web-enriched via DEERFLOW), saved as a Lead Comment.

    Side-effecting (writes a Comment to ERPNext). Without an LLM: ``llm_unavailable``, nothing written.
    """
    name = body.get("lead")
    lead = _get_doc("Lead", name) if name else None
    if not lead:
        return {"status": "error", "error": f"lead {name!r} not found", "action": "research"}
    signals = _research_signals(lead)
    out = llm(
        "You are a B2B research agent. Write a tight enrichment brief for this lead: likely "
        "company size/industry, what they probably care about, and 2-3 plausible buying signals "
        "to look for. Keep it factual and hedge what you don't know.\n\n"
        + _lead_brief(lead) + (f"\n\nWeb signals:\n{signals}" if signals else ""),
        420) if llm else None
    if not out:
        return {"status": "llm_unavailable", "action": "research", "lead": name, "written": False,
                "error": "no LLM available; nothing was written to ERPNext"}
    brief = out
    note = f"🤖 AGENT RESEARCH BRIEF:\n{brief}\n— agentic-crm" + (" [web-enriched]" if signals else " [from known fields]")
    posted = _add_comment("Lead", name, note)
    return {"status": "done" if posted else "partial", "action": "research", "lead": name,
            "brief": brief, "web_enriched": bool(signals)}


def draft_outreach(body: dict, llm: LLM | None = None) -> dict:
    """Draft a personalised first-touch email, saved as a Lead Comment for human review.

    DRAFTS ONLY — never auto-emails the prospect; a human sends it. Side-effecting (writes a
    Comment) but NOT approval-gated: nothing reaches a prospect from this action. Without an LLM:
    ``llm_unavailable``, nothing written.
    """
    name = body.get("lead")
    lead = _get_doc("Lead", name) if name else None
    if not lead:
        return {"status": "error", "error": f"lead {name!r} not found", "action": "draft_outreach"}
    draft = llm(
        f"You are an SDR for {TENANT}. Write a concise, personalised first-touch outreach email "
        "(<=120 words) to this lead. One clear value hook + one soft call to action. No fake "
        "specifics, no pricing. Return ONLY subject + body.\n\n" + _lead_brief(lead),
        300) if llm else None
    if not draft:
        return {"status": "llm_unavailable", "action": "draft_outreach", "lead": name, "written": False,
                "error": "no LLM available; nothing was written to ERPNext"}
    note = ("🤖 AGENT OUTREACH DRAFT (review before sending — never auto-sent):\n\n"
            f"{draft}\n— agentic-crm")
    posted = _add_comment("Lead", name, note)
    return {"status": "done" if posted else "partial", "action": "draft_outreach", "lead": name,
            "draft": draft, "posted_as": "Lead comment",
            "requires": "human approval to send"}


def qualify(body: dict) -> dict:
    """Advance a Lead's status (pipeline progression). Mutates the customer record beyond a draft, so it is
    APPROVAL-GATED: without a runtime-delivered `_approval` it only stages a `pending_approval` preview.

    Classification of the other actions (ungated by design): score_lead writes an agent-owned `lead_score` field +
    an auditable Comment, research / draft_outreach write only a Comment (a draft a human reads and sends); none
    of them sends anything to a prospect or changes a pipeline status. `ask` is read-only."""
    if not body.get("_approval"):    # gate INSIDE core: operator, routes and console tools are all covered
        return pending_approval("crm.qualify", lead_qualified=False)
    name = body.get("lead")
    new_status = body.get("status", "Replied")
    lead = _get_doc("Lead", name) if name else None
    if not lead:
        return {"status": "error", "error": f"lead {name!r} not found", "action": "qualify"}
    ok = _set_field("Lead", name, "status", new_status)
    _add_comment("Lead", name, f"🤖 agentic-crm advanced status → {new_status}")
    return {"status": "done" if ok else "error", "action": "qualify", "lead": name,
            "new_status": new_status if ok else lead.get("status")}


def ask(body: dict, llm: LLM | None = None) -> dict:
    """NL-to-CRM: answer a question over the live pipeline snapshot. Read-only."""
    q = body.get("q", "").strip()
    if not q:
        return {"status": "error", "error": "q (question) required", "action": "ask"}
    data = fetch_activity()
    ctx = {"kpis": data["kpis"], "stages": data["stages"],
           "queue": data["queue"][:15], "counts": data["counts"]}
    out = llm(
        "You are a CRM analyst. Answer the question using ONLY this live pipeline snapshot "
        "(ERPNext CRM). Be concise and cite numbers. If it's not answerable from the snapshot, "
        f"say so.\n\nSNAPSHOT:\n{json.dumps(ctx)[:3500]}\n\nQUESTION: {q}", 400) if llm else None
    if not out:
        return {"status": "llm_unavailable", "action": "ask", "q": q, "answer": None,
                "error": "no LLM available to answer"}
    return {"status": "done", "action": "ask", "q": q, "answer": out}
