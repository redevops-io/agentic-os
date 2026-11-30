"""Per-provider webhook verifiers: pure functions over (secret, raw body, lower-cased headers, now).

One rule for all of them: authenticity is decided over the **raw bytes** that arrived, before anything is parsed, with
constant-time comparisons, and a missing secret **fails closed** (a provider that is not configured accepts nothing).
Parsing (:func:`extract_identity`) happens only after a verifier said yes, and a body that does not parse falls back to
its own digest as the event identity rather than failing the delivery.

Schemes (all fixture-tested here; none has been exercised against the live provider from this repo):

==========  ==========================================================================================  ===============
provider    scheme                                                                                      replay bound
==========  ==========================================================================================  ===============
meta        ``X-Hub-Signature-256: sha256=<hex HMAC-SHA256(app secret, raw body)>``; ``hub.challenge``  dedup only
            GET handshake (:func:`meta_handshake`)
telegram    ``X-Telegram-Bot-Api-Secret-Token`` equals the ``secret_token`` given to ``setWebhook``     dedup only
stripe      ``Stripe-Signature: t=<ts>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`` (any v1 of     5 minutes
            several is accepted, for secret rolling)
generic     ``X-Webhook-Signature`` / ``X-Signature-256`` / ``X-Signature``: ``[sha256=]<hex HMAC>``     dedup only
chatwoot    ``X-Chatwoot-Signature: sha256=<hex HMAC(secret, "<X-Chatwoot-Timestamp>.<raw body>")>``    5 minutes
twenty      ``X-Twenty-Webhook-Signature: <hex HMAC(secret, "<ts ms>:<raw body>")>``                    5 minutes
frappe      ``X-Frappe-Webhook-Signature: base64(HMAC-SHA256(secret, raw body))`` (no timestamp)        dedup only
==========  ==========================================================================================  ===============

Provenance: the Chatwoot, Twenty and Frappe schemes were first written down in the unpushed local ref
``feat/integration`` (``workspace/webhooks.py``), which read them from the providers' public source. The functions here
are re-implemented, not copied: they return a reason, expose the signed timestamp, and take the clock as an argument.
Those three schemes are therefore as reliable as that reading was: treat them as unverified against a live service until
a recorded run says otherwise.

Telegram's scheme is a shared secret in a header, not a MAC over the body: it proves who sent the request, not that the
body is unchanged (deliver it over TLS, which Telegram requires for webhooks).

A provider whose signature carries no timestamp (Meta, Telegram, Frappe, generic) cannot be replay-bounded by time; the
inbox's durable dedup on ``(provider, event id)``, retained for the replay window, is its only replay defence.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

DEFAULT_TOLERANCE_S = 300
MAX_BODY_DEFAULT = 256 * 1024
MAX_BODY_META = 3 * 1024 * 1024            # Meta documents payloads up to 3 MB


@dataclass(frozen=True)
class Verified:
    ok: bool
    reason: str = ""
    timestamp: Optional[float] = None       # the provider-signed time (epoch seconds) when the scheme carries one


def _no(reason: str) -> Verified:
    return Verified(False, reason)


def _hex_hmac(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _int(text: str) -> Optional[int]:
    t = text.strip()
    return int(t) if re.fullmatch(r"\d{1,16}", t) else None


def digest_id(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


# ── Meta (WhatsApp Cloud API, Messenger, Instagram, Lead Ads) ──────────────────────────────────────────
def verify_meta(secret: str, body: bytes, headers: Mapping[str, str], now: float) -> Verified:
    if not secret:
        return _no("no app secret configured")
    sig = str(headers.get("x-hub-signature-256", "")).strip()
    if not sig.startswith("sha256="):
        return _no("missing or malformed X-Hub-Signature-256")
    return Verified(True) if _eq(_hex_hmac(secret, body), sig[len("sha256="):].lower()) else _no("bad signature")


_CHALLENGE = re.compile(r"[0-9A-Za-z_\-]{1,200}")


def meta_handshake(query: Mapping[str, str], verify_token: str) -> Optional[str]:
    """The ``hub.challenge`` to echo for a subscription handshake, or ``None`` to refuse. Fails closed without a configured token."""
    if not verify_token or query.get("hub.mode") != "subscribe":
        return None
    given = str(query.get("hub.verify_token", ""))
    challenge = str(query.get("hub.challenge", ""))
    if not given or not _eq(given, verify_token) or not _CHALLENGE.fullmatch(challenge):
        return None
    return challenge


# ── Telegram ───────────────────────────────────────────────────────────────────────────────────────────
def verify_telegram(secret: str, body: bytes, headers: Mapping[str, str], now: float) -> Verified:
    if not secret:
        return _no("no secret token configured")
    given = str(headers.get("x-telegram-bot-api-secret-token", ""))
    return Verified(True) if given and _eq(given, secret) else _no("bad secret token")


# ── Stripe ─────────────────────────────────────────────────────────────────────────────────────────────
def verify_stripe(secret: str, body: bytes, headers: Mapping[str, str], now: float,
                  tolerance_s: int = DEFAULT_TOLERANCE_S) -> Verified:
    if not secret:
        return _no("no signing secret configured")
    header = str(headers.get("stripe-signature", ""))
    ts: Optional[int] = None
    v1: list = []
    for part in header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            ts = _int(v)
        elif k == "v1" and re.fullmatch(r"[0-9a-fA-F]{64}", v.strip()):
            v1.append(v.strip().lower())
    if ts is None or not v1:
        return _no("missing or malformed Stripe-Signature")
    if abs(now - ts) > tolerance_s:
        return _no("timestamp outside the tolerance")
    expected = _hex_hmac(secret, str(ts).encode() + b"." + body)
    ok = False
    for cand in v1:                                   # no early exit: every candidate costs the same
        ok = _eq(expected, cand) or ok
    return Verified(True, timestamp=float(ts)) if ok else _no("bad signature")


# ── generic HMAC-SHA256 ────────────────────────────────────────────────────────────────────────────────
_GENERIC_HEADERS = ("x-webhook-signature", "x-signature-256", "x-signature")


def verify_generic(secret: str, body: bytes, headers: Mapping[str, str], now: float) -> Verified:
    if not secret:
        return _no("no secret configured")
    for h in _GENERIC_HEADERS:
        sig = str(headers.get(h, "")).strip()
        if sig:
            sig = sig[len("sha256="):] if sig.startswith("sha256=") else sig
            return Verified(True) if _eq(_hex_hmac(secret, body), sig.lower()) else _no("bad signature")
    return _no("no signature header")


# ── Chatwoot ───────────────────────────────────────────────────────────────────────────────────────────
def verify_chatwoot(secret: str, body: bytes, headers: Mapping[str, str], now: float,
                    tolerance_s: int = DEFAULT_TOLERANCE_S) -> Verified:
    if not secret:
        return _no("no secret configured")
    ts_text = str(headers.get("x-chatwoot-timestamp", "")).strip()
    sig = str(headers.get("x-chatwoot-signature", "")).strip()
    ts = _int(ts_text)
    if ts is None or not sig.startswith("sha256="):
        return _no("missing or malformed Chatwoot signature headers")
    if abs(now - ts) > tolerance_s:
        return _no("timestamp outside the tolerance")
    ok = _eq(_hex_hmac(secret, ts_text.encode() + b"." + body), sig[len("sha256="):].lower())
    return Verified(True, timestamp=float(ts)) if ok else _no("bad signature")


# ── Twenty (timestamp in epoch MILLISECONDS) ───────────────────────────────────────────────────────────
def verify_twenty(secret: str, body: bytes, headers: Mapping[str, str], now: float,
                  tolerance_s: int = DEFAULT_TOLERANCE_S) -> Verified:
    if not secret:
        return _no("no secret configured")
    ts_text = str(headers.get("x-twenty-webhook-timestamp", "")).strip()
    sig = str(headers.get("x-twenty-webhook-signature", "")).strip().lower()
    ts = _int(ts_text)
    if ts is None or not sig:
        return _no("missing or malformed Twenty signature headers")
    if abs(now * 1000 - ts) > tolerance_s * 1000:
        return _no("timestamp outside the tolerance")
    ok = _eq(_hex_hmac(secret, ts_text.encode() + b":" + body), sig)
    return Verified(True, timestamp=ts / 1000.0) if ok else _no("bad signature")


# ── Frappe / ERPNext native Webhook doctype ────────────────────────────────────────────────────────────
def verify_frappe(secret: str, body: bytes, headers: Mapping[str, str], now: float) -> Verified:
    if not secret:
        return _no("no secret configured")
    sig = str(headers.get("x-frappe-webhook-signature", "")).strip()
    if not sig:
        return _no("missing X-Frappe-Webhook-Signature")
    expected = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode()
    return Verified(True) if _eq(expected, sig) else _no("bad signature")


# ── identity extraction (only ever called after a verifier accepted the body) ──────────────────────────
def _json(body: bytes) -> Optional[Dict[str, Any]]:
    try:
        d = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return d if isinstance(d, dict) else None


def _clean(value: Any, limit: int = 100) -> str:
    return re.sub(r"[^\w.:\-]", "_", str(value))[:limit]


def _id_meta(body, headers):
    d = _json(body) or {}
    # a Meta delivery carries no id of its own; a retry redelivers the same bytes, so the digest is the identity
    return digest_id(body), _clean(d.get("object", "meta"))


def _id_telegram(body, headers):
    d = _json(body) or {}
    uid = d.get("update_id")
    if isinstance(uid, int) and not isinstance(uid, bool) and uid >= 0:
        kind = next((k for k in d if k != "update_id"), "update")
        return f"update:{uid}", _clean(kind)
    return digest_id(body), "update"


def _id_stripe(body, headers):
    d = _json(body) or {}
    eid = d.get("id")
    if isinstance(eid, str) and 0 < len(eid) <= 200:
        return _clean(eid, 200), _clean(d.get("type", "event"))
    return digest_id(body), "event"


def _id_generic(body, headers):
    d = _json(body) or {}
    hid = str(headers.get("x-event-id") or headers.get("x-webhook-id") or "").strip()
    eid = hid or (d.get("id") if isinstance(d.get("id"), (str, int)) and not isinstance(d.get("id"), bool) else "")
    etype = str(headers.get("x-event-type") or d.get("type") or d.get("event") or "event")
    return (_clean(eid, 200) if eid not in ("", None) else digest_id(body)), _clean(etype)


def _id_with_header(header: str, type_field: str):
    def f(body, headers):
        d = _json(body) or {}
        hid = str(headers.get(header, "")).strip()
        return (_clean(hid, 200) if hid else digest_id(body)), _clean(d.get(type_field, "event"))
    return f


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    verify: Callable[[str, bytes, Mapping[str, str], float], Verified]
    identify: Callable[[bytes, Mapping[str, str]], Tuple[str, str]]
    max_body: int = MAX_BODY_DEFAULT
    handshake: bool = False                 # answers a GET subscription handshake (Meta)
    #: a POST subscription validation (Microsoft Graph): ``validation(query) -> text | None``; the route answers 200 ``text/plain`` with the text before any delivery
    validation: Optional[Callable[[Mapping[str, str]], Optional[str]]] = None


PROVIDERS: Dict[str, ProviderSpec] = {
    "meta": ProviderSpec("meta", verify_meta, _id_meta, MAX_BODY_META, handshake=True),
    "telegram": ProviderSpec("telegram", verify_telegram, _id_telegram),
    "stripe": ProviderSpec("stripe", verify_stripe, _id_stripe),
    "generic": ProviderSpec("generic", verify_generic, _id_generic),
    "chatwoot": ProviderSpec("chatwoot", verify_chatwoot, _id_with_header("x-chatwoot-delivery", "event")),
    "twenty": ProviderSpec("twenty", verify_twenty, _id_with_header("x-twenty-webhook-nonce", "eventName")),
    "frappe": ProviderSpec("frappe", verify_frappe, _id_with_header("x-frappe-delivery", "event")),
}
#: the same scheme under the names people use for it
ALIASES = {"whatsapp": "meta", "messenger": "meta", "instagram": "meta", "facebook": "meta", "erpnext": "frappe"}


def provider_spec(name: str) -> Optional[ProviderSpec]:
    n = (name or "").lower()
    return PROVIDERS.get(ALIASES.get(n, n))


def canonical_provider(name: str) -> str:
    n = (name or "").lower()
    return ALIASES.get(n, n)


def now() -> float:
    return time.time()


# ── calendar change notifications (workflow W4): Google push channels and Microsoft Graph subscriptions ──────────────────
from . import calendar_webhooks as _calendar_webhooks   # noqa: E402  (after the table: it adds two providers to it)
_calendar_webhooks.register(PROVIDERS, ALIASES)
