"""agentic-support core — the pure Chatwoot REST client + agentic actions.

No web framework, no context-runtime: just httpx against a real Chatwoot core. This is the
layer the FastAPI app renders from AND the Mission Runtime operator invokes, so the
capability handlers can be tested against a fake Chatwoot without booting the whole console.

`draft_reply(body, blurb=...)` takes an optional narration callback — the LLM draft lives in
`app.py` (context-runtime); the action itself is deterministic and works with blurb=None
(a template fallback). resolve / escalate / send_onboarding are APPROVAL-GATED INSIDE this module: without a runtime-delivered
`_approval` they only stage a preview (`pending_approval`, executed False), whichever caller (operator, HTTP
route, console tool) invoked them. draft_reply posts a private note and stays ungated.
"""
from __future__ import annotations

import base64
import hmac
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from agentic_os.mission.operator_sdk import pending_approval
from agentic_os.secrets.bootstrap import managed_secret as _managed_secret   # the managed secret is never in os.environ

# ── config (env; seed.py writes agents/support/.env) ─────────────────────────
# Idempotent .env load so this module is self-sufficient when imported by the operator
# (i.e. without the FastAPI app having run its own loader first).
_ENV_FILE = Path(__file__).resolve().parent / ".env"
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

CHATWOOT_API_URL = os.environ.get("CHATWOOT_API_URL", "http://localhost:3003").rstrip("/")
CHATWOOT_API_TOKEN = os.environ.get("CHATWOOT_API_TOKEN", "")
CHATWOOT_ACCOUNT_ID = os.environ.get("CHATWOOT_ACCOUNT_ID", "1")
CHATWOOT_FRONT_URL = os.environ.get("CHATWOOT_FRONT_URL", "http://localhost:3003").rstrip("/")

# Who the app speaks for. The default is the demo tenant the seed data belongs to; an installation that connects its own Chatwoot sets its own name, because the name is
# written into text a customer reads (the welcome message) and into the drafts an agent reviews. SUPPORT_TENANT_DESCRIPTION is one clause for the model ("a ... firm");
# SUPPORT_TOPICS is what the welcome message offers help with. Neither is invented when unset: a custom tenant without them gets neutral wording.
DEMO_TENANT = "Meridian Wealth Management"
TENANT = (os.environ.get("SUPPORT_TENANT") or "").strip() or DEMO_TENANT
_IS_DEMO_TENANT = TENANT == DEMO_TENANT
TENANT_DESCRIPTION = (os.environ.get("SUPPORT_TENANT_DESCRIPTION") or "").strip() or ("a registered investment advisory firm" if _IS_DEMO_TENANT else "")
TOPICS = (os.environ.get("SUPPORT_TOPICS") or "").strip() or ("your statements, advisory fees, or your accounts" if _IS_DEMO_TENANT else "your account")
#: what a draft must not make up: the demo tenant is a financial firm, so returns are named; any tenant must not have figures or dates invented for it
NO_INVENTION = "do not invent specific returns, figures, or firm dates" if _IS_DEMO_TENANT else "do not invent figures, prices, dates or commitments"
SUBTITLE = "Front-line support that drafts, resolves, and escalates on a real Chatwoot core — a human reviews any public reply before it reaches the customer."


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


# --- Chatwoot REST client ----------------------------------------------------
def _headers() -> dict:
    return {"api_access_token": CHATWOOT_API_TOKEN, "Content-Type": "application/json"}


def _acct_base() -> str:
    return f"{CHATWOOT_API_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}"


def chatwoot_connected() -> bool:
    """True iff Chatwoot's Rails app answers AND the token authenticates.

    `/api` returns 200 for the bare Rails app; we additionally confirm the token
    works by hitting the account profile so "connected" means *usable*, not just up.
    """
    try:
        if not CHATWOOT_API_TOKEN:
            r = httpx.get(f"{CHATWOOT_API_URL}/api", timeout=3.0)
            return r.status_code == 200
        r = httpx.get(f"{_acct_base()}/conversations", headers=_headers(),
                      params={"status": "open", "page": 1}, timeout=4.0)
        return r.status_code == 200
    except Exception:
        return False


def _list_conversations(status: str) -> list[dict]:
    """All conversations in a status (open/pending/resolved), following pagination."""
    out: list[dict] = []
    page = 1
    with httpx.Client(timeout=10.0) as client:
        while True:
            r = client.get(f"{_acct_base()}/conversations", headers=_headers(),
                           params={"status": status, "page": page})
            r.raise_for_status()
            data = r.json().get("data", {})
            payload = data.get("payload", [])
            out.extend(payload)
            meta = data.get("meta", {})
            total = meta.get(f"{status}_count")
            if total is None:
                total = meta.get("all_count", len(out))
            if not payload or len(out) >= int(total):
                break
            page += 1
    return out


# --- live data + KPIs (cached briefly) ---------------------------------------
_CACHE: dict = {"ts": 0.0, "data": None}
_CACHE_TTL = 15.0


def _now_ts() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp())


def _age(created_ts: int | None) -> str:
    if not created_ts:
        return "—"
    secs = max(_now_ts() - int(created_ts), 0)
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _first_inbound(conv: dict) -> str:
    """The customer's opening message — the ticket subject the queue shows."""
    msgs = conv.get("messages") or []
    for m in msgs:
        # message_type 0 == incoming (from the customer).
        if m.get("message_type") == 0 and (m.get("content") or "").strip():
            return m["content"].strip()
    last = conv.get("last_non_activity_message") or {}
    if (last.get("content") or "").strip():
        return last["content"].strip()
    for m in msgs:
        if (m.get("content") or "").strip():
            return m["content"].strip()
    return "(no message)"


def _channel(conv: dict) -> str:
    """Display channel: the seeded source label if present, else the Chatwoot channel."""
    src = (conv.get("additional_attributes") or {}).get("source")
    if src:
        return str(src)
    ch = (conv.get("meta") or {}).get("channel", "")
    return ch.replace("Channel::", "") or "Web"


def _contact_name(conv: dict) -> str:
    return ((conv.get("meta") or {}).get("sender") or {}).get("name", "—")


def _truncate(s: str, n: int = 90) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def fetch_activity(force: bool = False) -> dict:
    """Pull REAL Chatwoot conversations and compute the support KPIs the dashboard renders."""
    now = time.time()
    if not force and _CACHE["data"] is not None and now - _CACHE["ts"] < _CACHE_TTL:
        return _CACHE["data"]

    connected = chatwoot_connected()
    by_status: dict[str, list[dict]] = {"open": [], "pending": [], "resolved": []}
    error = None
    if connected and CHATWOOT_API_TOKEN:
        for st in ("open", "pending", "resolved"):
            try:
                by_status[st] = _list_conversations(st)
            except Exception as e:  # network / auth hiccup — surface, don't crash the page
                error = str(e)

    open_c = by_status["open"]
    pending_c = by_status["pending"]
    resolved_c = by_status["resolved"]
    all_c = open_c + pending_c + resolved_c

    # --- KPIs straight from live conversations ---
    open_ct = len(open_c)
    pending_ct = len(pending_c)
    resolved_ct = len(resolved_c)
    total_ct = len(all_c)

    # First-response: share of conversations that already got an agent reply.
    replied = sum(1 for c in all_c if (c.get("first_reply_created_at") or 0))
    fr_pct = round(100 * replied / total_ct) if total_ct else 0

    # Resolution rate — a REAL ratio of measured counts. (We do NOT synthesize a CSAT score: Chatwoot's
    # CSAT survey is off by default on a fresh install, so there is no satisfaction data to report, and a
    # "believable" derived score would be a fabricated metric. Show the measured resolution rate instead.)
    resolved_rate = (resolved_ct / total_ct) if total_ct else 0

    # --- channel breakdown (real, from additional_attributes.source / channel) ---
    chan_counts: dict[str, int] = {}
    for c in all_c:
        ch = _channel(c)
        chan_counts[ch] = chan_counts.get(ch, 0) + 1
    chan_total = sum(chan_counts.values()) or 1
    channels = [
        {"label": k, "pct": int(round(100 * v / chan_total)), "count": v}
        for k, v in sorted(chan_counts.items(), key=lambda kv: kv[1], reverse=True)
    ]

    # --- live ticket queue: open + pending, urgent/high first, newest first ---
    PRIO_ORDER = {"urgent": 0, "high": 1, "medium": 2, "low": 3, None: 4}
    queue_src = sorted(
        open_c + pending_c,
        key=lambda c: (PRIO_ORDER.get(c.get("priority"), 4), -int(c.get("created_at") or 0)),
    )
    queue = [
        {
            "id": c.get("id"),
            "contact": _contact_name(c),
            "subject": _truncate(_first_inbound(c)),
            "channel": _channel(c),
            "priority": (c.get("priority") or "normal"),
            "status": c.get("status"),
            "age": _age(c.get("created_at")),
        }
        for c in queue_src
    ]

    data = {
        "tenant": TENANT,
        "core": "chatwoot",
        "connected": connected,
        "error": error,
        "front_url": CHATWOOT_FRONT_URL,
        "kpis": [
            {"label": "Open tickets", "value": str(open_ct),
             "note": f"{pending_ct} pending · {resolved_ct} resolved"},
            {"label": "First response", "value": f"{fr_pct}%",
             "note": f"{replied}/{total_ct} replied · SLA 30m"},
            {"label": "Resolved", "value": str(resolved_ct),
             "note": f"of {total_ct} total tickets"},
            {"label": "Resolution rate", "value": f"{int(resolved_rate * 100)}%",
             "note": f"{resolved_ct}/{total_ct} tickets resolved"},
        ],
        "channels": channels,
        "queue": queue,
        "counts": {"open": open_ct, "pending": pending_ct, "resolved": resolved_ct, "total": total_ct},
    }
    _CACHE.update(ts=now, data=data)
    return data


# --- agentic actions (deterministic Chatwoot API work) -----------------------
def _get_conversation(conv_id: int) -> dict | None:
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.get(f"{_acct_base()}/conversations/{conv_id}", headers=_headers())
            if r.status_code == 200:
                return r.json()
    except Exception:
        pass
    return None


def draft_reply(body: dict, blurb: Callable[[str], str | None] | None = None) -> dict:
    """Draft a reply to a customer ticket and post it as a PRIVATE NOTE.

    A private note is internal-only — the customer never sees it. Sending a *public*
    reply is the human-reviewable step; the agent stages the draft as a note and flags
    that a human should approve before it goes out. Real Chatwoot call:
      POST /conversations/{id}/messages  with {message_type:"outgoing", private:true}

    `blurb` is an optional narration callback (the LLM draft lives in app.py); with
    blurb=None a deterministic template is used, so the action never breaks offline.
    """
    conv_id = body.get("conversation_id")
    if not conv_id:
        return {"status": "error", "error": "conversation_id required", "action": "draft_reply"}

    conv = _get_conversation(int(conv_id))
    if not conv:
        return {"status": "error", "error": f"conversation {conv_id} not found", "action": "draft_reply"}

    contact = _contact_name(conv)
    subject = _first_inbound(conv)
    channel = _channel(conv)

    # LLM draft (optional) → deterministic fallback.
    llm = blurb(
        f"You are a friendly, professional client-service agent for {TENANT}{(', ' + TENANT_DESCRIPTION) if TENANT_DESCRIPTION else ''}. "
        "Draft a concise reply (3-5 sentences) to this client message. "
        f"Be concrete, set a next step, and {NO_INVENTION}. "
        f"Customer: {contact}. Channel: {channel}. Message: \"{subject}\". "
        "Return ONLY the reply text, no preamble."
    ) if blurb else None
    if llm:
        draft = llm
        source = "governed in-boundary model"
    else:
        first = contact.split()[0] if contact and contact != "—" else "there"
        draft = (
            f"Hi {first}, thanks for reaching out to {TENANT} — we've received your "
            f"message and a team member is reviewing it now. We'll follow up shortly with next "
            f"steps; if this is time-sensitive, reply here or call our office and we'll prioritize it. "
            f"We appreciate your patience."
        )
        source = "deterministic template"

    note = (
        "🤖 AGENT DRAFT (private — review before sending to customer):\n\n"
        f"{draft}\n\n"
        f"— drafted by agentic-support [{source}] for ticket #{conv_id} ({channel}). "
        "Convert to a public reply in Chatwoot to send."
    )

    posted = False
    cw_status = None
    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.post(
                f"{_acct_base()}/conversations/{conv_id}/messages",
                headers=_headers(),
                json={"content": note, "message_type": "outgoing", "private": True},
            )
            cw_status = r.status_code
            posted = r.status_code in (200, 201)
    except Exception as e:
        return {"status": "error", "error": str(e), "action": "draft_reply"}

    return {
        "status": "done" if posted else "error",
        "action": "draft_reply",
        "conversation_id": int(conv_id),
        "contact": contact,
        "subject": _truncate(subject),
        "draft_source": source,
        "draft": draft,
        "posted_as": "private_note",
        "chatwoot_status": cw_status,
        "requires": "human approval to send as public reply",
        "summary": (
            f"Drafted a reply to ticket #{conv_id} ({contact}) and posted it as a PRIVATE NOTE "
            f"in Chatwoot ({source}). A human reviews + converts it to a public reply before the "
            f"customer sees anything."
        ),
    }


def _welcome_text(name: str, plan: str | None) -> str:
    """Deterministic welcome copy for a freshly-onboarded customer."""
    first = name.split()[0] if name and name != "—" else "there"
    plan_line = (
        f" You're all set on the {plan} plan." if plan else " Your account is all set up."
    )
    return (
        f"Hi {first}, welcome to {TENANT}! 🎉{plan_line} "
        "Your dedicated client-service team is here whenever you need us — just reply to this "
        f"message with any questions about {TOPICS}, and "
        f"we'll take great care of you. Thanks for choosing {TENANT}."
    )


def send_onboarding(body: dict) -> dict:
    """Send a welcome message to a newly-onboarded customer. Real Chatwoot calls:
      POST /conversations                         (create a welcome conversation)
      POST /conversations/{id}/messages           (post the outgoing welcome message)

    Handler input may carry `customer` and/or `subscription` (e.g. the upstream
    subscription result). A supplied `conversation_id` reuses an existing thread instead
    of creating a new one. The welcome message is OUTGOING — this is a proactive
    onboarding touch, not a human-reviewed reply, so it goes straight to the customer.
    """
    if not body.get("_approval"):
        return pending_approval("support.send_onboarding", onboarding_sent=False)
    customer = body.get("customer") or {}
    subscription = body.get("subscription") or {}
    if isinstance(customer, str):
        customer = {"name": customer}
    name = (customer.get("name") or customer.get("full_name") or body.get("name") or "—")
    plan = (subscription.get("plan") or subscription.get("plan_name")
            or body.get("plan") or None)

    welcome = _welcome_text(str(name), plan if plan is None else str(plan))

    conv_id = body.get("conversation_id")
    create_payload: dict = {}
    if not conv_id:
        # Chatwoot's POST /conversations REQUIRES an inbox (and the contact's source_id in it). Never attempt a
        # malformed create: fail with a clear config_error before any write.
        inbox_id = body.get("inbox_id") or os.environ.get("CHATWOOT_INBOX_ID", "").strip()
        source_id = body.get("source_id") or os.environ.get("CHATWOOT_SOURCE_ID", "").strip()
        if not inbox_id:
            return {"status": "config_error", "action": "send_onboarding", "onboarding_sent": False,
                    "error": "inbox_id required to create an onboarding conversation: pass `inbox_id` (and "
                             "optionally `source_id`/`contact_id`) or set CHATWOOT_INBOX_ID (and "
                             "CHATWOOT_SOURCE_ID). Nothing was sent.",
                    "missing": ["inbox_id"]}
        try:
            inbox_id = int(inbox_id)
        except (TypeError, ValueError):
            return {"status": "config_error", "action": "send_onboarding", "onboarding_sent": False,
                    "error": f"inbox_id must be an integer, got {inbox_id!r}. Nothing was sent.",
                    "missing": ["inbox_id"]}
        create_payload = {"inbox_id": inbox_id, "additional_attributes": {"source": "onboarding"}}
        if source_id:
            create_payload["source_id"] = str(source_id)
        if body.get("contact_id"):
            create_payload["contact_id"] = body["contact_id"]
    try:
        with httpx.Client(timeout=15.0) as client:
            # Create a welcome conversation unless the caller supplied one.
            if not conv_id:
                rc = client.post(
                    f"{_acct_base()}/conversations",
                    headers=_headers(),
                    json=create_payload,
                )
                if rc.status_code not in (200, 201):
                    return {"status": "error", "action": "send_onboarding",
                            "error": f"conversation create failed ({rc.status_code})",
                            "chatwoot_status": rc.status_code}
                payload = rc.json() or {}
                conv_id = payload.get("id") or (payload.get("payload") or {}).get("id")
            if not conv_id:
                return {"status": "error", "action": "send_onboarding",
                        "error": "no conversation id from Chatwoot"}
            rm = client.post(
                f"{_acct_base()}/conversations/{conv_id}/messages",
                headers=_headers(),
                json={"content": welcome, "message_type": "outgoing"},
            )
            posted = rm.status_code in (200, 201)
            cw_status = rm.status_code
            verified = False
            if posted:
                msg_id = None
                try:
                    msg_id = (rm.json() or {}).get("id")
                except Exception:  # noqa: BLE001
                    pass
                verified = _readback_outgoing(client, conv_id, welcome, msg_id)
    except Exception as e:
        return {"status": "error", "error": str(e), "action": "send_onboarding"}

    out = {
        "action": "send_onboarding",
        "conversation_id": int(conv_id),
        "customer": str(name),
        "plan": (str(plan) if plan is not None else None),
        "chatwoot_status": cw_status,
        "message": welcome,
        "message_verified": verified,
    }
    if not posted:
        return {**out, "status": "error", "onboarding_sent": False}
    if not verified:
        return {**out, "status": "unverified", "onboarding_sent": False,
                "error": "Chatwoot accepted the message POST but the read-back of the conversation did not show "
                         "it as an outgoing, non-private message; not reporting it as sent."}
    return {**out, "status": "done", "onboarding_sent": True,
            "summary": (f"Welcome message to {name} is recorded in Chatwoot conversation #{conv_id} as an "
                        "outgoing message (read back). Channel delivery itself is Chatwoot's async job.")}


def _readback_outgoing(client, conv_id, content: str, msg_id=None) -> bool:
    """GET the conversation's messages and confirm ours is there, outgoing and not private."""
    try:
        r = client.get(f"{_acct_base()}/conversations/{conv_id}/messages", headers=_headers())
        if r.status_code != 200:
            return False
        data = r.json()
        msgs = data.get("payload") if isinstance(data, dict) else data
        for m in msgs or []:
            if not isinstance(m, dict) or m.get("private"):
                continue
            if m.get("message_type") not in (1, "outgoing"):
                continue
            if (msg_id is not None and m.get("id") == msg_id) or (m.get("content") or "").strip() == content.strip():
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def resolve(body: dict) -> dict:
    """Toggle a conversation's status (open ↔ resolved). Real Chatwoot call:
      POST /conversations/{id}/toggle_status
    """
    if not body.get("_approval"):
        return pending_approval("support.resolve", ticket_resolved=False)
    conv_id = body.get("conversation_id")
    if not conv_id:
        return {"status": "error", "error": "conversation_id required", "action": "resolve"}
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.post(
                f"{_acct_base()}/conversations/{conv_id}/toggle_status",
                headers=_headers(),
                json={"status": "resolved"},
            )
            ok = r.status_code in (200, 201)
            new_status = (r.json().get("payload", {}) or {}).get("current_status") if ok else None
    except Exception as e:
        return {"status": "error", "error": str(e), "action": "resolve"}
    return {
        "status": "done" if ok else "error",
        "action": "resolve",
        "conversation_id": int(conv_id),
        "new_status": new_status,
        "chatwoot_status": r.status_code,
        "summary": f"Toggled ticket #{conv_id} status via Chatwoot (now: {new_status}).",
    }


def escalate(body: dict) -> dict:
    """Escalate: set priority urgent + assign. Real Chatwoot calls:
      POST /conversations/{id}/toggle_priority
      POST /conversations/{id}/assignments   ({"assignee_id": N} or {"team_id": N})
    An explicit ``assignee_id`` (agent) or ``team_id`` (Chatwoot team, which does its own routing) is REQUIRED:
    we never guess an assignee (the old code assigned agents[0]). Missing → error, nothing is written.
    """
    if not body.get("_approval"):
        return pending_approval("support.escalate", ticket_escalated=False)
    conv_id = body.get("conversation_id")
    if not conv_id:
        return {"status": "error", "error": "conversation_id required", "action": "escalate"}
    assignee_id, team_id = body.get("assignee_id"), body.get("team_id")
    if not assignee_id and not team_id:
        return {"status": "error", "action": "escalate", "error": "assignee_required",
                "message": "escalate needs an explicit assignee_id (agent) or team_id (Chatwoot team); "
                           "no default assignee is chosen. Nothing was changed.",
                "conversation_id": int(conv_id)}
    assignment = {"assignee_id": assignee_id} if assignee_id else {"team_id": team_id}
    results = {}
    try:
        with httpx.Client(timeout=10.0) as client:
            rp = client.post(
                f"{_acct_base()}/conversations/{conv_id}/toggle_priority",
                headers=_headers(), json={"priority": "urgent"},
            )
            results["priority_status"] = rp.status_code
            ra = client.post(
                f"{_acct_base()}/conversations/{conv_id}/assignments",
                headers=_headers(), json=assignment,
            )
            results["assign_status"] = ra.status_code
            if 200 <= ra.status_code < 300:
                results.update(assignment)
    except Exception as e:
        return {"status": "error", "error": str(e), "action": "escalate"}
    ok = results.get("priority_status") in (200, 201) and results.get("assign_status") in (200, 201)
    who = (f"agent #{results['assignee_id']}" if results.get("assignee_id")
           else f"team #{results['team_id']}" if results.get("team_id") else None)
    return {
        "status": "done" if ok else "error",
        "action": "escalate",
        "conversation_id": int(conv_id),
        "results": results,
        "summary": (
            f"Escalated ticket #{conv_id}: priority set to URGENT" + (f" and assigned to {who}." if who else
                                                                      " but the assignment FAILED.")
        ),
    }
