"""Webhook verifiers for calendar change notifications (workflow W4): Google Calendar push channels and Microsoft Graph change notifications.

Neither provider signs a notification with a MAC over its body. Each proves "this came from the subscription you made" with a **secret you chose when you
made it** and that the provider hands back, so a verifier here can only check that echo; the rest of the defence is that **a notification is never state, only a
reason to look**: the worker re-reads the calendar through the boundary (``calendar.event.read``) and decides from that, so a forged or replayed notification can
at worst cause a read. What each verifier implements, and what is NOT verified (nothing here was run against either provider; the schemes are from the public
documentation as remembered on 2026-11-30, and the pages for lifetimes and renewal were not read):

=====================  =================================================================================================  =================================
provider               scheme                                                                                             replay bound
=====================  =================================================================================================  =================================
``google_calendar``    ``events.watch`` made a channel with an ``id`` and OUR ``token``; every notification is a POST     dedup on ``(channel id, message
                       with an EMPTY body and ``X-Goog-Channel-ID``, ``X-Goog-Channel-Token`` (our token, echoed),        number)``; an expired channel is
                       ``X-Goog-Resource-ID``, ``X-Goog-Resource-State`` (``sync`` once at creation, then ``exists`` /     refused
                       ``not_exists``), ``X-Goog-Message-Number`` (increasing per channel), ``X-Goog-Channel-Expiration``
``microsoft_graph_     a subscription made with OUR ``clientState`` (at most 128 characters); every notification is a      dedup on the digest of the body (a
calendar``             JSON ``{"value": [...]}`` whose items each carry that ``clientState``; before the subscription      retry redelivers the same bytes)
                       exists Graph POSTs ``?validationToken=<opaque>`` and requires a 200 ``text/plain`` answer that
                       is exactly the token (see :func:`graph_validation`); lifecycle notifications
                       (``reauthorizationRequired``, ``subscriptionRemoved``, ``missed``) arrive the same way
=====================  =================================================================================================  =================================

Unverified, and flagged to the person who connects a real account: how long a Google channel or a Graph calendar subscription may live and what renews it (this
repository does not renew either: a deployment that needs it renews them, and a lifecycle notification is surfaced, not acted on); whether Google ever sends a body;
whether Graph batches notifications for several subscriptions to one URL; Graph "rich" notifications (``includeResourceData``, encrypted content and
``validationTokens``) are **not supported** and are refused; the authenticity of a Graph lifecycle notification is the same ``clientState`` echo.
"""
from __future__ import annotations

import datetime as _dt
import email.utils
import json
import re
from typing import Any, Dict, Mapping, Optional, Tuple


def _w():
    """``webhook_verifiers``, imported on use: that module registers these providers at its end, so importing it at the top here would be circular."""
    from . import webhook_verifiers   # noqa: PLC0415
    return webhook_verifiers


def _no(reason: str):
    return _w().Verified(False, reason)


def _ok():
    return _w().Verified(True)


def _eq(a: str, b: str) -> bool:
    return _w()._eq(a, b)


def _clean(value: Any, limit: int = 100) -> str:
    return _w()._clean(value, limit)


def _json(body: bytes):
    return _w()._json(body)


GOOGLE = "google_calendar"
GRAPH = "microsoft_graph_calendar"
_CHANNEL_ID = re.compile(r"[A-Za-z0-9\-_+/=]{1,64}")        # Google: a channel id is a UUID or a similar unique string of at most 64 characters
_RESOURCE_ID = re.compile(r"[A-Za-z0-9\-_+/=.~]{1,200}")
_MSGNO = re.compile(r"\d{1,12}")
GOOGLE_STATES = ("sync", "exists", "not_exists")
MAX_GRAPH_ITEMS = 256
MAX_BODY = 256 * 1024


# ── Google Calendar push channel ───────────────────────────────────────────────────────────────────────
def verify_google_calendar(secret: str, body: bytes, headers: Mapping[str, str], now: float):
    if not secret:
        return _no("no channel token configured")
    token = str(headers.get("x-goog-channel-token", ""))
    if not token or not _eq(token, secret):
        return _no("missing or wrong channel token")
    cid = str(headers.get("x-goog-channel-id", ""))
    if not _CHANNEL_ID.fullmatch(cid):
        return _no("missing or malformed channel id")
    if not _RESOURCE_ID.fullmatch(str(headers.get("x-goog-resource-id", ""))):
        return _no("missing or malformed resource id")
    if str(headers.get("x-goog-resource-state", "")) not in GOOGLE_STATES:
        return _no("unknown resource state")
    if not _MSGNO.fullmatch(str(headers.get("x-goog-message-number", ""))):
        return _no("missing or malformed message number")
    exp = str(headers.get("x-goog-channel-expiration", "")).strip()
    if exp:
        try:
            at = email.utils.parsedate_to_datetime(exp).astimezone(_dt.timezone.utc).timestamp()
        except (TypeError, ValueError):
            return _no("malformed channel expiration")
        if now > at + 300:
            return _no("the channel has expired")
    return _ok()


def _id_google(body: bytes, headers: Mapping[str, str]) -> Tuple[str, str]:
    return f"{_clean(headers.get('x-goog-channel-id', ''), 64)}:{_clean(headers.get('x-goog-message-number', ''), 12)}", _clean(headers.get("x-goog-resource-state", "exists"))


# ── Microsoft Graph change notifications ───────────────────────────────────────────────────────────────
def _notifications(body: bytes) -> Optional[list]:
    d = _json(body)
    v = (d or {}).get("value")
    return v if isinstance(v, list) and v and all(isinstance(x, dict) for x in v) else None


def verify_graph_calendar(secret: str, body: bytes, headers: Mapping[str, str], now: float):
    if not secret:
        return _no("no clientState configured")
    items = _notifications(body)
    if items is None:
        return _no("not a change notification")
    if len(items) > MAX_GRAPH_ITEMS:
        return _no("too many notifications in one delivery")
    ok = True
    for it in items:                                           # every item must carry our clientState; no early exit, so every item costs the same
        ok = isinstance(it.get("clientState"), str) and _eq(it["clientState"], secret) and ok
        if "encryptedContent" in it or "validationTokens" in it:
            return _no("rich notifications (encrypted resource data) are not supported")
    if not ok:
        return _no("clientState does not match")
    d = _json(body) or {}
    if "validationTokens" in d:
        return _no("rich notifications (encrypted resource data) are not supported")
    return _ok()


def _id_graph(body: bytes, headers: Mapping[str, str]) -> Tuple[str, str]:
    it = (_notifications(body) or [{}])[0]
    kind = it.get("changeType") or (f"lifecycle:{it['lifecycleEvent']}" if it.get("lifecycleEvent") else "notification")
    return _w().digest_id(body), _clean(kind)


_TOKEN_OK = re.compile(r"[\x21-\x7e]{1,2048}")                 # printable ASCII, no space; the token is opaque to us


def graph_validation(query: Mapping[str, str]) -> Optional[str]:
    """The text to answer a Graph subscription validation with: the ``validationToken`` query parameter, exactly, as ``text/plain`` with status 200.
    ``None`` (the route refuses) when there is no token or it is not a plausible opaque token: it is echoed back to the caller, so it is never reflected unchecked
    (no markup characters; the route also answers ``text/plain`` and ``nosniff``)."""
    t = query.get("validationToken")
    if not isinstance(t, str) or not _TOKEN_OK.fullmatch(t) or any(c in t for c in "<>\"'&"):
        return None
    return t


def register(providers: Dict[str, Any], aliases: Dict[str, str]) -> None:
    """Add the two calendar providers to the webhook verifier table (called once from ``webhook_verifiers``)."""
    ProviderSpec = _w().ProviderSpec
    providers[GOOGLE] = ProviderSpec(GOOGLE, verify_google_calendar, _id_google, 64 * 1024)
    providers[GRAPH] = ProviderSpec(GRAPH, verify_graph_calendar, _id_graph, MAX_BODY, validation=graph_validation)
    aliases.update({"gcalendar": GOOGLE, "google-calendar": GOOGLE, "graph_calendar": GRAPH, "msgraph_calendar": GRAPH})
