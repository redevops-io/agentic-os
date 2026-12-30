"""Apps a person connects in the desktop app: the credential is checked with the app itself, kept only if it works, and
can be removed again.

Why: Apps -> Available -> "Connect & verify" in the desktop build used to drop the typed credential and answer with a
simulated success (``SampleProjectionProvider.connect_app``) or a refusal the screen ignored. Nothing was checked, nothing
was stored, and the screen still said the key was in the credential broker (finding UIA-03 of the Mac App Store UI audit).

What happens now, behind the desktop gate only (``create_app(capability=...)``):

1. ``POST /api/apps/<provider>/connect`` with ``{"fields": {<field name>: <value>}}``. The fields are the ones the app's
   setup card lists; the secret ones are required.
2. The credential is checked with the app's OWN lightweight authenticated call, over HTTPS (plain HTTP only to this
   computer, for an app the person runs here): Slack ``auth.test``, Stripe ``/v1/balance``, a Twenty ``/rest/companies``
   page of one, ... For the connector apps this is the adapter's ``connect()`` of ``redevops-connectors``; for the
   business applications the dashboards read, the same probe their client uses.
3. Only a credential the app accepted is stored. In a desktop build whose launcher handed over the key, that is the app's own encrypted credential store
   (:data:`agentic_os.desktop_credentials.CREDENTIALS`, name ``apps/<provider>``, master key in the operating system's secret store, handed
   over by the launcher); without a launcher, a production-grade store the deployment is configured with. It is read back only through the credential broker's
   grant -> redeem -> destroy -> revoke. With neither, nothing is checked or saved and the card says why. A
   small record without any secret (when, which account, what the app said) is kept in the per-user state directory, so
   the connection is still there after a restart.
4. ``POST /api/apps/<provider>/disconnect`` deletes the stored secret and the record. ``POST /api/apps/<provider>/check``
   repeats the check with the stored credential.

No secret is ever returned by an API, written to a log, or put in an error text: a provider's answer is reduced to plain
words and every submitted value is removed from it before it is shown.

What a connection does is said on the card (``what_it_does``) and is true: the business applications feed the dashboards
named there; the connector apps are verified and kept, and nothing in this version reads from them or acts through them.

Not offered here (they need something this build cannot do, see ``NOT_OFFERED``): Gmail and Google Calendar (a Google
sign-in this build does not have; a pasted access token expires within the hour), QuickBooks and Xero (an OAuth consent
that returns to a fixed registered address; the local server's port changes at every start), Web research (it has no
account to check).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

#: The secret store namespace (and, by the single-user rule of agentic_os/secrets/resolve.py, the tenant) of app credentials.
NAMESPACE = "apps"
RECORDS_FILE = "app-connections.json"
MAX_FIELD_CHARS = 4096
MAX_DETAIL_CHARS = 200
CHECK_TIMEOUT_S = 15.0
MAX_EVENTS = 50
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_PROVIDER = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

#: Connector apps that are offered in the desktop build: each has a real authenticated check in its adapter's ``connect()``.
OFFERED_CONNECTORS: Tuple[str, ...] = ("slack", "hubspot", "stripe", "klaviyo", "ayrshare", "blotato", "postiz", "whatsapp_business",
                                       "whatsapp_waha", "polar", "apollo", "shopify")
#: Connector apps the desktop build does not offer, and why (said in the report and kept here so a test pins it).
NOT_OFFERED: Dict[str, str] = {
    "gmail": "needs a Google sign-in this build does not have; a pasted Google access token expires within about an hour",
    "google_calendar": "needs a Google sign-in this build does not have; a pasted Google access token expires within about an hour",
    "quickbooks": "needs an OAuth consent that returns to a fixed, registered address; this app's local address changes at every start",
    "xero": "needs an OAuth consent that returns to a fixed, registered address; this app's local address changes at every start",
    "web": "has no account to check: fetching a public page needs no key, and a search key cannot be checked without spending a search",
}
#: Non-secret fields a check cannot do without (the connector guides mark only secrets as such).
_REQUIRED_CONFIG = {"whatsapp_business": ("phone_number_id",), "shopify": ("shop",), "whatsapp_waha": ("base_url",)}
#: Non-secret fields that are an address the credential is sent to: HTTPS, or plain HTTP to this computer only.
_ADDRESS_FIELDS = ("base_url", "url", "search_base")


@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    secret: bool = True
    required: bool = True
    example: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "label": self.label, "secret": self.secret, "optional": not self.required, "example": self.example}


@dataclass(frozen=True)
class Verified:
    """The outcome of a check. ``ok`` only when the app itself accepted the credential."""
    ok: bool
    account: str = ""
    detail: str = ""                 # what the app said, scrubbed and short; never a secret
    reason: str = ""                 # "" | "rejected" | "unreachable" | "insecure" | "invalid"


@dataclass(frozen=True)
class AppSpec:
    provider: str
    display_name: str
    used_for: str
    fields: Tuple[FieldSpec, ...]
    check: Callable[[Dict[str, str]], Verified]
    does: str                        # what the connection does in this app, in plain words (true)
    manual_steps: Tuple[str, ...] = ()
    required_scopes: Tuple[str, ...] = ()
    setup_url: str = ""
    common_errors: Tuple[Tuple[str, str], ...] = ()
    kind: str = "connector"          # "connector" | "business"
    card: Optional[Dict[str, Any]] = None   # a connector app's shipped guide card, served while it is not connected


def product() -> str:
    """The app's name as its window shows it in the Mac App Store build; elsewhere a neutral "this app" (the default build has its own name)."""
    from .distribution import STORE_NAME, is_mac_app_store  # noqa: PLC0415
    return STORE_NAME if is_mac_app_store() else "this app"


def _Product() -> str:
    """:func:`product` at the start of a sentence: the Store name keeps its own spelling ("rAIls Apps")."""
    p = product()
    return p if p != "this app" else "This app"


# ── address policy ────────────────────────────────────────────────────────────────────────────────────────────────────
def _loopback(host: str) -> bool:
    h = (host or "").strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def address_problem(url: str) -> str:
    """Why a credential may not be sent to ``url`` ("" when it may): HTTPS anywhere, plain HTTP only to this computer."""
    try:
        u = urlsplit(url)
    except ValueError:
        return "is not a web address"
    if u.scheme not in ("http", "https") or not u.hostname:
        return "is not a web address (it should start with https://)"
    if u.username or u.password:
        return "must not contain a user name or password"
    if u.scheme == "http" and not _loopback(u.hostname):
        return "must start with https:// (plain http:// is accepted only for an app running on this computer)"
    return ""


class InsecureAddress(Exception):
    pass


class GuardedTransport:
    """The connectors' transport seam with the address policy in front of it: a request to a plain-HTTP address that is not this
    computer is refused before anything (a credential included) leaves the process, and no check waits longer than
    :data:`CHECK_TIMEOUT_S`."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        #: set when a request got no usable answer (no connection, a timeout, a 5xx/429): an adapter may report that as a refusal
        self.unreachable = False

    def request(self, method: str, url: str, *, headers: Optional[Mapping[str, str]] = None, body: Optional[bytes] = None,
                timeout: float = 30.0) -> Any:
        why = address_problem(url)
        if why:
            raise InsecureAddress(why)
        try:
            resp = self._inner.request(method, url, headers=headers, body=body, timeout=min(float(timeout or CHECK_TIMEOUT_S), CHECK_TIMEOUT_S))
        except Exception:
            self.unreachable = True
            raise
        status = int(getattr(resp, "status", 0) or 0)
        if status == 429 or status >= 500:
            self.unreachable = True
        return resp


def default_transport() -> Any:
    from redevops_connectors import UrllibTransport  # noqa: PLC0415
    return UrllibTransport(user_agent="rails-apps/1.0")


# ── checks ────────────────────────────────────────────────────────────────────────────────────────────────────────────
_UNREACHABLE = re.compile(r"^(timeout|transport failure|http 5\d\d|http 599|http 429)|TransportTimeout|URLError|ConnectError|Timeout", re.I)


def _short(text: str) -> str:
    t = _CONTROL.sub(" ", str(text or "")).strip()
    return t[:MAX_DETAIL_CHARS]


def connector_check(provider: str, transport_factory: Callable[[], Any]) -> Callable[[Dict[str, str]], Verified]:
    """The adapter's own ``connect()`` (redevops-connectors) with the submitted fields as the material it resolves."""
    def check(fields: Dict[str, str]) -> Verified:
        from redevops_connectors import InMemorySecretResolver  # noqa: PLC0415
        from redevops_connectors import providers as P  # noqa: PLC0415
        cls = {"slack": P.SlackAdapter, "hubspot": P.HubSpotAdapter, "stripe": P.StripeAdapter, "klaviyo": P.KlaviyoAdapter,
               "ayrshare": P.AyrshareAdapter, "blotato": P.BlotatoAdapter, "postiz": P.PostizAdapter, "whatsapp_business": P.WhatsAppAdapter,
               "whatsapp_waha": P.WhatsAppWahaAdapter, "polar": P.PolarAdapter, "apollo": P.ApolloAdapter,
               "shopify": getattr(P, "ShopifyAdapter", None)}.get(provider)
        if cls is None:
            return Verified(False, reason="invalid", detail="this app cannot be checked in this build")
        ref = f"{provider}:check"
        resolver = InMemorySecretResolver()
        resolver.put(ref, {k: v for k, v in fields.items() if v})
        config = {k: v for k, v in fields.items() if v}
        guard = GuardedTransport(transport_factory())
        try:
            adapter = cls(transport=guard, resolver=resolver, credential_ref=ref)
            state = adapter.connect(config, ref)
        except InsecureAddress as e:
            return Verified(False, reason="insecure", detail=f"the address {e}")
        except Exception as e:  # noqa: BLE001 - a bad value or a failing call is a refusal, never a crash
            far = guard.unreachable or bool(_UNREACHABLE.search(type(e).__name__))
            return Verified(False, reason="unreachable" if far else "rejected", detail=type(e).__name__)
        finally:
            resolver.delete(ref)
        if getattr(state, "connected", False):
            return Verified(True, account=_short(getattr(state, "account_ref", "") or ""), detail=_short(getattr(state, "detail", "") or ""))
        detail = _short(getattr(state, "detail", "") or "")
        far = guard.unreachable or bool(_UNREACHABLE.search(detail))
        return Verified(False, detail="" if far and not _UNREACHABLE.search(detail) else detail, reason="unreachable" if far else "rejected")
    return check


def _http_check(url: str, *, method: str = "GET", headers: Optional[Mapping[str, str]] = None, params: Optional[Mapping[str, Any]] = None,
                json_body: Any = None, http: Any = None) -> Tuple[int, Any, str]:
    """(status, parsed JSON or None, "" | why it was not sent). Never follows a redirect: a credential goes to the address the person gave."""
    why = address_problem(url)
    if why:
        return 0, None, why
    import httpx  # noqa: PLC0415
    client = http or httpx
    try:
        r = client.request(method, url, headers=dict(headers or {}), params=dict(params or {}), json=json_body,
                           timeout=CHECK_TIMEOUT_S, follow_redirects=False)
    except Exception as e:  # noqa: BLE001
        return -1, None, type(e).__name__
    try:
        data = r.json()
    except ValueError:
        data = None
    return r.status_code, data, ""


def _graded(status: int, why: str, *, account: str = "", ok_detail: str = "") -> Verified:
    if why and status == 0:
        return Verified(False, reason="insecure", detail=f"the address {why}")
    if status < 0:
        return Verified(False, reason="unreachable", detail=why)
    if 200 <= status < 300:
        return Verified(True, account=_short(account), detail=_short(ok_detail))
    if status in (429,) or status >= 500 or 300 <= status < 400:
        return Verified(False, reason="unreachable", detail=f"http {status}")
    return Verified(False, reason="rejected", detail=f"http {status}")


_HTTP_ONLY = re.compile(r"^http (\d{3})$")
_STATUS_WORDS = {401: "the key was not accepted", 403: "this key is not allowed to do that", 404: "there is no such page at that address",
                 429: "too many requests for now", 500: "the app had an internal error", 502: "the app did not answer",
                 503: "the app is not available for now", 504: "the app did not answer in time"}


def _status_words(said: str) -> str:
    """A bare ``http 401`` (all a provider said) in words a person can read, with the code kept for support: ``the key was not accepted,
    error 401``. Anything else the provider said is left as it is."""
    m = _HTTP_ONLY.match(said or "")
    if not m:
        return said
    code = int(m.group(1))
    words = _STATUS_WORDS.get(code)
    return f"{words}, error {code}" if words else f"error {code}"


def _base(fields: Mapping[str, str], key: str = "base_url") -> str:
    return str(fields.get(key, "")).strip().rstrip("/")


def _check_twenty(f: Dict[str, str], http: Any = None) -> Verified:
    st, _d, why = _http_check(f"{_base(f)}/rest/companies", headers={"Authorization": f"Bearer {f.get('api_key', '')}"},
                              params={"limit": 1}, http=http)
    return _graded(st, why, account=_base(f))


def _check_erpnext(f: Dict[str, str], http: Any = None) -> Verified:
    st, d, why = _http_check(f"{_base(f)}/api/method/frappe.auth.get_logged_user",
                             headers={"Authorization": f"token {f.get('api_key', '')}:{f.get('api_secret', '')}"}, http=http)
    user = str((d or {}).get("message") or "") if isinstance(d, dict) else ""
    if 200 <= st < 300 and not user:
        return Verified(False, reason="rejected", detail="ERPNext did not name a signed-in user")
    return _graded(st, why, account=user)


def _check_chatwoot(f: Dict[str, str], http: Any = None) -> Verified:
    acct = chatwoot_account(f)
    if not acct:
        return Verified(False, reason="invalid", detail="the account id is a number")
    st, _d, why = _http_check(f"{_base(f)}/api/v1/accounts/{acct}/conversations", headers={"api_access_token": f.get("api_token", "")},
                              params={"status": "open"}, http=http)
    return _graded(st, why, account=f"account {acct}")


def _check_lago(f: Dict[str, str], http: Any = None) -> Verified:
    st, _d, why = _http_check(f"{_base(f)}/api/v1/customers", headers={"Authorization": f"Bearer {f.get('api_key', '')}"},
                              params={"per_page": 1, "page": 1}, http=http)
    return _graded(st, why, account=_base(f))


def _check_umami(f: Dict[str, str], http: Any = None) -> Verified:
    st, d, why = _http_check(f"{_base(f)}/api/auth/login", method="POST", json_body={"username": f.get("username", ""), "password": f.get("password", "")},
                             http=http)
    if 200 <= st < 300 and not (isinstance(d, dict) and d.get("token")):
        return Verified(False, reason="rejected", detail="Umami did not return a session")
    return _graded(st, why, account=str(f.get("username", "")))


def _check_listmonk(f: Dict[str, str], http: Any = None) -> Verified:
    import base64  # noqa: PLC0415
    tok = base64.b64encode(f"{f.get('api_user', '')}:{f.get('api_token', '')}".encode()).decode()
    st, _d, why = _http_check(f"{_base(f)}/api/lists", headers={"Authorization": f"Basic {tok}"}, params={"per_page": 1}, http=http)
    return _graded(st, why, account=str(f.get("api_user", "")))


_ADDR = "Address (https://… or http://localhost:PORT)"


def business_specs(http: Any = None) -> List[AppSpec]:
    """The business applications the dashboards read, connectable from the Apps screen. They run on a server the person or their
    company runs, or on this computer (for example in Docker), and are reached over HTTPS, or over plain HTTP on this computer only
    (``address_problem``); the app only reads from them."""
    def reads(name: str, boards: str) -> str:
        return (f"The {boards} read from {name}. {_Product()} only reads; it never changes anything in {name}. The key is kept encrypted on this "
                "computer and is not shown again.")
    return [
        AppSpec("twenty", "Twenty CRM", "Deals and accounts for the Revenue and sales dashboard.",
                (FieldSpec("base_url", _ADDR, secret=False, example="https://crm.example.com"), FieldSpec("api_key", "API key")),
                lambda f: _check_twenty(f, http), reads("Twenty CRM", "Revenue and sales dashboard and its drill-downs"),
                manual_steps=("In Twenty: Settings → APIs & Webhooks → Create API key.", "Copy the key, and the address you open Twenty at."),
                kind="business"),
        AppSpec("erpnext", "ERPNext", "Invoices, payments and suppliers for the Financial health, Profit and loss and Suppliers dashboards.",
                (FieldSpec("base_url", _ADDR, secret=False, example="https://erp.example.com"), FieldSpec("api_key", "API key"),
                 FieldSpec("api_secret", "API secret")),
                lambda f: _check_erpnext(f, http), reads("ERPNext", "Financial health, Profit and loss events and Suppliers and procurement dashboards"),
                manual_steps=("In ERPNext: open your user (or a read-only API user) → API Access → Generate Keys.",
                              "Copy the API key and the API secret (the secret is shown once)."), kind="business"),
        AppSpec("chatwoot", "Chatwoot", "Conversations for the Customer support dashboard.",
                (FieldSpec("base_url", _ADDR, secret=False, example="https://support.example.com"), FieldSpec("api_token", "Access token"),
                 FieldSpec("account_id", "Account id (the number in Chatwoot's address after /accounts/)", secret=False, example="1")),
                lambda f: _check_chatwoot(f, http), reads("Chatwoot", "Customer support dashboard"),
                manual_steps=("In Chatwoot: Profile settings → Access token → copy it.", "The account id is the number in the address after /accounts/."),
                kind="business"),
        AppSpec("lago", "Lago billing", "Customers, invoices and subscriptions for the Financial health dashboard.",
                (FieldSpec("base_url", "API address (https://… or http://localhost:PORT)", secret=False, example="https://billing-api.example.com"), FieldSpec("api_key", "API key")),
                lambda f: _check_lago(f, http), reads("Lago", "Financial health dashboard"),
                manual_steps=("In Lago: Developers → API keys → copy the key.", "Use the address of Lago's API, not of its web app."), kind="business"),
        AppSpec("umami", "Umami analytics", "Page views and conversions for the Market and conversion dashboard.",
                (FieldSpec("base_url", _ADDR, secret=False, example="https://analytics.example.com"),
                 FieldSpec("username", "User name", secret=False), FieldSpec("password", "Password"),
                 FieldSpec("website_id", "Website id (optional)", secret=False, required=False)),
                lambda f: _check_umami(f, http), reads("Umami", "Market and conversion dashboard"),
                manual_steps=("Use an Umami user that can view the website (a view-only user is enough).",), kind="business"),
        AppSpec("listmonk", "Listmonk", "Campaigns and lists for the Marketing and social dashboard.",
                (FieldSpec("base_url", _ADDR, secret=False, example="https://lists.example.com"), FieldSpec("api_user", "API user", secret=False),
                 FieldSpec("api_token", "API token")),
                lambda f: _check_listmonk(f, http), reads("Listmonk", "Marketing and social dashboard"),
                manual_steps=("In Listmonk: Admin → Users → New → type API, role with read access → copy the token.",), kind="business"),
    ]


#: dashboard source id -> the app whose connection feeds it (agentic_os/dashboards/sources.py)
DASHBOARD_SOURCES: Dict[str, str] = {"twenty": "twenty", "erpnext": "erpnext", "economics": "erpnext", "chatwoot": "chatwoot", "lago": "lago",
                                     "umami": "umami", "listmonk": "listmonk", "postiz": "postiz"}

#: The apps whose connection a dashboard reads.
_FEEDS = frozenset(DASHBOARD_SOURCES.values())

_CONNECTOR_DOES = ("{app} checked this {what} with {name} and keeps it encrypted on this computer. Nothing in this version reads from "
                   "{name} or acts through it yet, so Today, Projects and the dashboards do not change. You can check it again or disconnect at any time.")
#: Said once on the Apps screen of the desktop app, for every card (no app is named: the cards are the shipped catalogue).
STORAGE_NOTE = ("{app} checks the key with the app first and keeps it only if the app accepts it, encrypted on this computer. It is never shown "
                "again; Sidekick and the model never see it.")
#: The two headings of the Apps screen's Available list, in both editions (no app is named: the cards are the shipped catalogue). The
#: applications that feed a dashboard come first; a connector that nothing in this version reads is listed under "Connect only".
GROUPS = {"feeds": {"title": "Feeds a dashboard",
                    "note": "Connect one of these and the dashboard that reads it appears under Work, Dashboards."},
          "connect_only": {"title": "Connect only: nothing in this version reads from it yet",
                           "note": ("{app} checks the key with the app and keeps it, so it is ready for a later version. Today, Projects and the "
                                    "dashboards do not change when you connect one of these.")}}
CONNECTOR_NOTE = ("What a connection does in this version: {app} checks the key with the app and keeps it. A dashboard that lists the app under "
                  "\"how to enable it\" then reads from it; nothing else reads from a connected app or acts through it yet. A connected card says "
                  "what its connection does.")
_POSTIZ_DOES = ("{app} checked this key with Postiz and keeps it encrypted on this computer. The Marketing and social dashboard reads your "
                "scheduled and published posts from Postiz; nothing is posted from this app.")


def connector_specs(transport_factory: Callable[[], Any] = default_transport, offered: Sequence[str] = OFFERED_CONNECTORS) -> List[AppSpec]:
    """The connector apps of redevops-connectors that this build offers, from their setup guides. Empty without the plugin."""
    try:
        from redevops_connectors import SETUP_GUIDES  # noqa: PLC0415
    except ImportError:
        return []
    out = []
    for pid in offered:
        g = SETUP_GUIDES.get(pid)
        if g is None:
            continue
        req = _REQUIRED_CONFIG.get(pid, ())
        fields = tuple(FieldSpec(c.name, c.label, secret=bool(c.secret), required=bool(c.secret) or c.name in req, example=c.example)
                       for c in g.credential_fields)
        what = "token" if any(f.secret and "token" in f.label.lower() for f in fields) else "key"
        out.append(AppSpec(pid, g.display_name, g.used_for, fields, connector_check(pid, transport_factory),
                           _POSTIZ_DOES.format(app=_Product()) if pid == "postiz" else _CONNECTOR_DOES.format(app=_Product(), what=what, name=g.display_name),
                           manual_steps=tuple(g.manual_steps), required_scopes=tuple(g.required_scopes), setup_url=g.setup_url,
                           common_errors=tuple(g.common_errors), card=guide_card(g)))
    return out


def guide_card(g: Any) -> Dict[str, Any]:
    """The card of a connector app that is not connected: exactly its shipped setup guide, nothing added (the apps list of a real installation
    may serve only these, see packaging/acceptance/demo_isolation.py)."""
    return {"provider": g.provider, "display_name": g.display_name, "used_for": g.used_for, "state": "NOT_CONNECTED", "health": "mut", "verified": "",
            "capabilities": [], "setup_url": g.setup_url, "manual_steps": list(g.manual_steps), "required_scopes": list(g.required_scopes),
            "credential_fields": [{"name": c.name, "label": c.label, "secret": c.secret} for c in g.credential_fields],
            "source_runtime": "connector", "source_refs": [f"app:{g.provider}", f"guide:{g.provider}"]}


# ── credentials (where a connected app's key is kept) ────────────────────────────────────────────────────────────────
class BrokerVault:
    """A credential store and its broker: ``store.put`` at ``<namespace>/<provider>``, read through the broker, ``store.revoke``."""

    def __init__(self, store: Any, broker: Any, *, namespace: str = NAMESPACE) -> None:
        self.store, self.broker, self.namespace = store, broker, namespace

    def _ref(self, provider: str, recorded: str = "") -> Any:
        from runtime_contracts.protocol.secrets import SecretRef  # noqa: PLC0415
        prov = getattr(self.store, "provider", "") or recorded
        return SecretRef(provider=prov, namespace=self.namespace, path=provider, key="value" if prov == "vault" else None)

    def put(self, provider: str, value: bytes) -> str:
        ref = self.store.put(namespace=self.namespace, path=provider, value=value, classifications=("credential",))
        return str(getattr(ref, "provider", "") or "")

    def read(self, provider: str, recorded: str = "") -> bytes:
        return _redeem(self.broker, self._ref(provider, recorded), tenant=self.namespace)

    def delete(self, provider: str, recorded: str = "") -> None:
        self.store.revoke(self._ref(provider, recorded))


class DesktopVault:
    """The desktop credential store (``agentic_os.desktop_credentials``, a desktop build once its launcher opened it): kept with
    its ``put``/``delete`` under ``apps/<provider>``, read through its broker."""

    PREFIX = "apps/"

    def __init__(self, credentials: Any) -> None:
        self.credentials = credentials

    def _name(self, provider: str) -> str:
        return self.PREFIX + provider

    def put(self, provider: str, value: bytes) -> str:
        self.credentials.put(self._name(provider), value.decode("utf-8"))
        return "encrypted-file"

    def read(self, provider: str, recorded: str = "") -> bytes:
        from runtime_contracts.protocol.secrets import SecretRef  # noqa: PLC0415
        from agentic_os import desktop_credentials as dc  # noqa: PLC0415
        ref = SecretRef(provider="encrypted-file", namespace=dc.NAMESPACE, path=self._name(provider), version="1")
        return _redeem(self.credentials.broker(), ref, tenant=dc.NAMESPACE)

    def delete(self, provider: str, recorded: str = "") -> None:
        self.credentials.delete(self._name(provider))


_CREDENTIALS_PROVIDER: Optional[Callable[[], Any]] = None


def set_credentials_provider(fn: Optional[Callable[[], Any]]) -> None:
    """Where app credentials are kept: ``fn()`` returns a vault (``put``/``read``/``delete``), a ``(store, broker)`` pair, or None when
    no secure store is available. Without it :func:`configured_credentials` decides."""
    global _CREDENTIALS_PROVIDER
    _CREDENTIALS_PROVIDER = fn


_PRODUCTION_BACKENDS = ("encrypted-file", "keyring", "vault", "keepassxc")


def _as_vault(found: Any) -> Any:
    if found is None or hasattr(found, "read"):
        return found
    store, broker = found
    return BrokerVault(store, broker)


def configured_credentials() -> Any:
    """Where this process keeps app credentials, asked at each use (the Store build's key arrives on stdin after the server starts):

    1. a provider set with :func:`set_credentials_provider`;
    2. the desktop credential store once the launcher has opened it (a desktop build whose launcher opened it);
    3. the store this process is configured with (``REDEVOPS_SECRET_BACKEND``) when it is production-grade and writable.

    None otherwise. A development store (environment variables, a plaintext file) is never used for a person's app credentials."""
    if _CREDENTIALS_PROVIDER is not None:
        return _as_vault(_CREDENTIALS_PROVIDER())
    try:
        from agentic_os.desktop_credentials import CREDENTIALS  # noqa: PLC0415
    except ImportError:
        CREDENTIALS = None  # noqa: N806
    if CREDENTIALS is not None and CREDENTIALS.available:
        return DesktopVault(CREDENTIALS)
    backend = (os.environ.get("REDEVOPS_SECRET_BACKEND") or "").strip().lower()
    if backend not in _PRODUCTION_BACKENDS:
        return None
    try:
        from agentic_os.secrets import build_credential_broker  # noqa: PLC0415
        store, broker = build_credential_broker(backend)
    except Exception as e:  # noqa: BLE001 - the type only: a message may name a path
        log.warning("app connections: the configured credential store is not usable (%s)", type(e).__name__)
        return None
    return BrokerVault(store, broker) if getattr(store, "is_production_grade", False) else None


def _redeem(broker: Any, ref: Any, *, tenant: str = NAMESPACE) -> bytes:
    """The stored value through the broker: grant -> redeem -> destroy -> revoke, for this one read. ``tenant`` is the store namespace
    (the single-user rule of the local broker)."""
    from runtime_contracts.protocol.secrets import CredentialRequest, CredentialRequirement  # noqa: PLC0415
    from runtime_contracts.protocol.security import AuthorityContext, PrincipalRef  # noqa: PLC0415
    cap = "apps.connection.read"
    authority = AuthorityContext(authority_id="apps", principal=PrincipalRef(id="apps", kind="service", tenant=tenant),
                                 purpose="app-connection", scope=(cap,))
    requirement = CredentialRequirement(name="app-connection", required_scopes=(cap,), secret_ref=ref, max_ttl_seconds=60)
    request = CredentialRequest(request_id=uuid.uuid4().hex, mission_id="apps", node_id="apps", capability_id=cap, tenant_id=tenant,
                                authority_context_id=authority.chain_ref, requirement=requirement, requested_ttl_seconds=60)
    grant = broker.grant(request, authority_context=authority)
    try:
        material = broker.redeem(grant, capability_id=cap, mission_id="apps")
        try:
            return bytes(material.bytes())
        finally:
            material.destroy()
    finally:
        try:
            broker.revoke_grant(grant.grant_id, reason="after use")
        except Exception:  # noqa: BLE001
            pass


def _no_store_text() -> str:
    from .distribution import is_mac_app_store  # noqa: PLC0415
    if is_mac_app_store():
        return (f"{_Product()} could not open its encrypted key store, so nothing was checked or saved. Quit {product()} and open it again; "
                "if this stays, the Mac's Keychain did not give the app its key.")
    from .desktop_credentials import store_name  # noqa: PLC0415
    return (f"{_Product()} could not open its encrypted key store, so nothing was checked or saved. Open {product()} from its launcher "
            f"window (Start & open): the launcher gives it the key from {store_name()}. If this stays, {store_name()} did not give the app its key.")


def _secret_values(spec: "AppSpec", fields: Mapping[str, str]) -> List[str]:
    """The values to remove from anything shown: every secret field's (an address or a user name is shown as typed)."""
    secret = {f.name for f in spec.fields if f.secret}
    return [v for k, v in fields.items() if k in secret]


class ConnectionsError(Exception):
    """A request the service refuses before checking anything. ``status`` is the HTTP status to answer with; the text is plain words."""

    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status
        self.text = text


CHATWOOT_NO_ACCOUNT = ("Chatwoot is connected without a usable account id (the number in Chatwoot's address after /accounts/): "
                       "disconnect Chatwoot on the Apps screen and connect it again with its account id. Nothing is read from or "
                       "written to another account.")


def chatwoot_account(fields: Mapping[str, Any]) -> str:
    """The Chatwoot account a connection names: a positive number, or "" when it names none (never a default account)."""
    acct = str((fields or {}).get("account_id") or "").strip()
    return acct if acct.isascii() and acct.isdigit() and int(acct) > 0 else ""


class ConnectionProblem(ValueError):
    """A stored connection that cannot be used as it is; the text says what the person does about it."""


# ── the service ──────────────────────────────────────────────────────────────────────────────────────────────────────
def default_records_path(env: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if env is None else env
    from .desktop_profile import state_dir  # noqa: PLC0415
    return os.path.join(state_dir(e), RECORDS_FILE)


class AppConnections:
    """The connections a person made in this desktop app. Thread-safe; every change is written to the records file at once."""

    def __init__(self, *, specs: Sequence[AppSpec], credentials: Callable[[], Any] = configured_credentials,
                 records_path: Optional[str] = None, clock: Callable[[], float] = time.time,
                 on_change: Optional[Callable[[str], None]] = None) -> None:
        self._specs: Dict[str, AppSpec] = {s.provider: s for s in specs}
        self._credentials = lambda: _as_vault(credentials())
        self._path = records_path
        self._clock = clock
        self._lock = threading.RLock()
        self._listeners: List[Callable[[str], None]] = [on_change] if on_change else []
        #: the records file as this process last read or wrote it: another process (the launcher's Apps view) writes the same file
        self._seen: Optional[Tuple[int, int, int]] = None
        self._data = self._load()

    # records
    def _load(self) -> Dict[str, Any]:
        empty: Dict[str, Any] = {"schema": "aos.app-connections/v1", "apps": {}, "events": []}
        if not self._path:
            return empty
        self._seen = self._stamp()
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return empty
        except (OSError, ValueError) as e:
            log.warning("app connections: the records file could not be read (%s); starting with none", type(e).__name__)
            return empty
        if not isinstance(raw, dict) or not isinstance(raw.get("apps"), dict):
            return empty
        apps = {k: v for k, v in raw["apps"].items() if isinstance(k, str) and _PROVIDER.match(k) and isinstance(v, dict)}
        events = [e for e in raw.get("events") or [] if isinstance(e, dict)][-MAX_EVENTS:]
        return {**empty, "apps": apps, "events": events}

    def _save(self) -> None:
        if not self._path:
            return
        d = os.path.dirname(self._path)
        if d:
            os.makedirs(d, mode=0o700, exist_ok=True)
        tmp = f"{self._path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)
        self._seen = self._stamp()

    def _stamp(self) -> Optional[Tuple[int, int, int]]:
        try:
            st = os.stat(self._path)
        except (OSError, TypeError):
            return None
        return (st.st_ino, st.st_size, st.st_mtime_ns)

    def _refresh_locked(self) -> List[str]:
        """Read the records file again when another process changed it since this one last read or wrote it (the launcher's Apps view and
        the browser are two processes on one file). Before every read and every change: a change made elsewhere is seen at once, and a save
        here never brings back what was removed elsewhere. The providers whose record changed; the caller tells the listeners."""
        if not self._path or self._stamp() == self._seen:
            return []
        old = self._data["apps"]
        self._data = self._load()
        new = self._data["apps"]
        return sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))

    def _refresh(self) -> None:
        with self._lock:
            changed = self._refresh_locked()
        for p in changed:
            self._changed(p)

    def add_listener(self, fn: Callable[[str], None]) -> None:
        self._listeners.append(fn)

    def _changed(self, provider: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(provider)
            except Exception:  # noqa: BLE001
                log.warning("app connections: a change listener failed", exc_info=False)

    def _event(self, provider: str, text: str) -> None:
        ev = {"id": uuid.uuid4().hex[:12], "at": self._clock(), "provider": provider, "text": text}
        self._data["events"] = (self._data.get("events") or [])[-(MAX_EVENTS - 1):] + [ev]

    # catalog
    def spec(self, provider: str) -> Optional[AppSpec]:
        return self._specs.get(provider)

    def specs(self) -> List[AppSpec]:
        return list(self._specs.values())

    def has(self, provider: str) -> bool:
        self._refresh()
        with self._lock:
            return provider in self._data["apps"]

    def record(self, provider: str) -> Optional[Dict[str, Any]]:
        self._refresh()
        with self._lock:
            r = self._data["apps"].get(provider)
            return dict(r) if r else None

    def events(self) -> List[Dict[str, Any]]:
        self._refresh()
        with self._lock:
            return [dict(e) for e in self._data.get("events") or []]

    def store_available(self) -> bool:
        try:
            return self._credentials() is not None
        except Exception:  # noqa: BLE001
            return False

    # validation and wording
    def _fields(self, spec: AppSpec, submitted: Any) -> Dict[str, str]:
        if not isinstance(submitted, Mapping):
            raise ConnectionsError(422, "Fill in the fields of the card and try again.")
        known = {f.name: f for f in spec.fields}
        out: Dict[str, str] = {}
        for name, value in submitted.items():
            if name not in known:
                continue
            if not isinstance(value, str):
                raise ConnectionsError(422, f"{known[name].label} must be text.")
            v = value.strip()
            if len(v) > MAX_FIELD_CHARS or _CONTROL.search(v):
                raise ConnectionsError(422, f"{known[name].label} is too long or contains characters that cannot be part of it.")
            if v:
                out[name] = v
        missing = [f.label for f in spec.fields if f.required and not out.get(f.name)]
        if missing:
            raise ConnectionsError(422, "Fill in: " + ", ".join(missing) + ".")
        for name in _ADDRESS_FIELDS:
            if out.get(name):
                why = address_problem(out[name])
                if why:
                    raise ConnectionsError(422, f"{known[name].label.split(' (')[0]} {why}.")
        return out

    @staticmethod
    def _scrub(text: str, values: Sequence[str]) -> str:
        out = str(text or "")
        for v in sorted((v for v in values if v and len(v) >= 4), key=len, reverse=True):
            out = out.replace(v, "«hidden»")
        return _short(out)

    def _plain(self, spec: AppSpec, v: Verified, fields: Mapping[str, str]) -> str:
        said = _status_words(self._scrub(v.detail, _secret_values(spec, fields)))
        secret_labels = " and ".join(f.label for f in spec.fields if f.secret) or "credential"
        if v.reason == "insecure":
            return f"Nothing was sent: {said}."
        if v.reason == "unreachable":
            return (f"{_Product()} could not reach {spec.display_name}" + (f" ({said})" if said else "") +
                    ". Check the internet connection" + (" and the address" if any(f.name in _ADDRESS_FIELDS for f in spec.fields) else "") +
                    ", then try again. Nothing was saved.")
        if v.reason == "invalid":
            return f"{said[:1].upper() + said[1:] if said else 'This connection cannot be checked'}. Nothing was saved."
        fix = next((f for s, f in spec.common_errors if s and s.lower() in (v.detail or "").lower()), "")
        return (f"{spec.display_name} did not accept the {secret_labels}" + (f" (it said: {said})" if said else "") + ". "
                + (fix + " " if fix else "Check that you copied all of it and that it has not expired or been revoked. ") + "Nothing was saved.")

    # operations
    def connect(self, provider: str, submitted: Any) -> Dict[str, Any]:
        spec = self._specs.get(provider)
        if spec is None:
            raise ConnectionsError(404, "This app cannot be connected in this version.")
        fields = self._fields(spec, submitted)
        vault = self._credentials()
        if vault is None:
            raise ConnectionsError(409, _no_store_text())
        v = spec.check(dict(fields))
        if not v.ok:
            return self._outcome(spec, False, detail=self._plain(spec, v, fields))
        try:
            kept_in = vault.put(provider, json.dumps({"fields": fields}).encode("utf-8"))
        except Exception as e:  # noqa: BLE001
            log.warning("app connections: %s could not be stored (%s)", provider, type(e).__name__)
            raise ConnectionsError(409, f"{spec.display_name} accepted the key, but {product()} could not save it, so it is not connected.") from None
        now = self._clock()
        hidden = _secret_values(spec, fields)
        account = self._scrub(v.account, hidden)
        with self._lock:
            elsewhere = self._refresh_locked()
            # the address the app was reached at (a non-secret field), for the installation's configuration view; never a secret field
            public = {f.name for f in spec.fields if not f.secret}
            address = next((fields[k] for k in _ADDRESS_FIELDS if k in public and fields.get(k)), "")
            self._data["apps"][provider] = {"connected_at": now, "verified_at": now, "account": account,
                                            "detail": self._scrub(v.detail, hidden), "last_check": "ok",
                                            "ref": {"provider": kept_in, "path": provider}, "address": self._scrub(address, hidden)[:300]}
            self._event(provider, f"{spec.display_name} connected" + (f" ({account})" if account else ""))
            self._save()
        for p in {*elsewhere, provider}:
            self._changed(p)
        return self._outcome(spec, True, account=account,
                             detail=f"Connected to {spec.display_name}" + (f" as {account}" if account else "") + ". The key was checked and saved.")

    def _recorded(self, provider: str) -> str:
        return str(((self.record(provider) or {}).get("ref") or {}).get("provider", "") or "")

    def fields(self, provider: str) -> Optional[Dict[str, str]]:
        """The stored fields of a connected app, read through the broker for one use; None when not connected or not readable."""
        if not self.has(provider):
            return None
        vault = self._credentials()
        if vault is None:
            return None
        try:
            raw = vault.read(provider, self._recorded(provider))
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            log.info("app connections: the stored credential of %s was not read (%s)", provider, type(e).__name__)
            return None
        f = data.get("fields") if isinstance(data, dict) else None
        return {str(k): str(v) for k, v in f.items()} if isinstance(f, dict) else None

    def check(self, provider: str) -> Dict[str, Any]:
        spec = self._specs.get(provider)
        if spec is None or not self.has(provider):
            raise ConnectionsError(404, "This app is not connected.")
        fields = self.fields(provider)
        if fields is None:
            with self._lock:
                self._refresh_locked()
                rec = self._data["apps"].get(provider)
                if rec is not None:
                    rec.update(last_check="missing", checked_at=self._clock())
                    self._save()
            return self._outcome(spec, False, detail=f"The saved key for {spec.display_name} could not be read. Disconnect and connect it again.")
        v = spec.check(dict(fields))
        now = self._clock()
        with self._lock:
            elsewhere = self._refresh_locked()       # disconnected elsewhere while the check ran: nothing is written back
            rec = self._data["apps"].get(provider)
            if rec is not None:
                if v.ok:
                    rec.update(verified_at=now, checked_at=now, last_check="ok", detail=self._scrub(v.detail, _secret_values(spec, fields)))
                else:
                    rec.update(checked_at=now, last_check="failed", failure=self._plain(spec, v, fields))
                self._event(provider, f"{spec.display_name} checked: " + ("the key works" if v.ok else "the check failed"))
                self._save()
        for p in {*elsewhere, provider}:
            self._changed(p)
        if v.ok:
            return self._outcome(spec, True, account=(self.record(provider) or {}).get("account", ""), detail=f"{spec.display_name} accepted the saved key.")
        return self._outcome(spec, False, connected_record=True, detail=self._plain(spec, v, fields))

    def disconnect(self, provider: str) -> Dict[str, Any]:
        spec = self._specs.get(provider)
        if spec is None:
            raise ConnectionsError(404, "This app cannot be connected in this version.")
        removed_secret = True
        vault = self._credentials()
        if vault is not None:
            try:
                vault.delete(provider, self._recorded(provider))
            except Exception as e:  # noqa: BLE001
                removed_secret = False
                log.warning("app connections: the stored credential of %s was not deleted (%s)", provider, type(e).__name__)
        elif self.has(provider):
            removed_secret = False
        if not removed_secret:
            raise ConnectionsError(409, f"The saved key for {spec.display_name} could not be deleted, so it is still connected. Try again.")
        with self._lock:
            elsewhere = self._refresh_locked()
            was = self._data["apps"].pop(provider, None)
            if was is not None:
                self._event(provider, f"{spec.display_name} disconnected; its key was deleted")
            self._save()
        for p in {*elsewhere, provider}:
            self._changed(p)
        return self._outcome(spec, False, detail=f"{spec.display_name} is disconnected and its saved key was deleted.")

    # projections
    @staticmethod
    def _when(ts: Any) -> str:
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
        except (TypeError, ValueError, OverflowError):
            return ""

    def _outcome(self, spec: AppSpec, connected: bool, *, account: str = "", detail: str = "", connected_record: bool = False) -> Dict[str, Any]:
        return {"provider": spec.provider, "state": "VERIFIED_READ" if connected or connected_record else "NOT_CONNECTED",
                "connected": connected or connected_record, "verified": connected, "account_ref": account, "detail": detail}

    def row(self, spec: AppSpec) -> Dict[str, Any]:
        rec = self.record(spec.provider)
        if rec is None and spec.card is not None:
            return json.loads(json.dumps(spec.card))         # not connected: the shipped guide card, unchanged
        base = {"provider": spec.provider, "display_name": spec.display_name, "used_for": spec.used_for, "capabilities": [],
                "setup_url": spec.setup_url, "manual_steps": list(spec.manual_steps), "required_scopes": list(spec.required_scopes),
                "credential_fields": [f.as_dict() for f in spec.fields], "kind": spec.kind, "connect_mode": "fields",
                "storage_note": (_Product() + " checks it with " + spec.display_name + " first and keeps it only if it works, encrypted on this "
                                 "computer. It is never shown again; Sidekick and the model never see it."),
                "what_it_does": spec.does, "source_runtime": "connector", "source_refs": [f"app:{spec.provider}"]}
        if rec is None:
            return {**base, "state": "NOT_CONNECTED", "health": "mut", "verified": ""}
        account = str(rec.get("account") or "")
        if rec.get("last_check") == "failed":
            verified = f"Last check {self._when(rec.get('checked_at'))} failed. {rec.get('failure', '')}".strip()
            health = "bad"
        elif rec.get("last_check") == "missing":
            verified, health = "The saved key could not be read. Disconnect and connect it again.", "bad"
        else:
            verified, health = f"Checked with {spec.display_name} {self._when(rec.get('verified_at'))}" + (f" · {account}" if account else ""), "ok"
        return {**base, "state": "VERIFIED_READ", "health": health, "verified": verified, "account": account,
                "connected_at": rec.get("connected_at"), "can_disconnect": True, "can_check": True}

    def rows(self) -> List[Dict[str, Any]]:
        return [self.row(s) for s in self._specs.values()]

    def catalogue_rows(self) -> List[Dict[str, Any]]:
        """The connector apps, for the apps list: a shipped guide card each, or the connection made here. One that a dashboard reads comes first."""
        conn = [s for s in self._specs.values() if s.kind == "connector"]
        return [self.row(s) for s in sorted(conn, key=lambda s: s.provider not in _FEEDS)]

    def business_rows(self) -> List[Dict[str, Any]]:
        """The business applications the dashboards read (not connector apps, so not on the apps list)."""
        return [self.row(s) for s in self._specs.values() if s.kind == "business"]

    def connect_info(self) -> Dict[str, Any]:
        """What the Apps screen of the desktop app adds to the shipped cards: where a key is kept and what a connection does in this version
        (said once, for every app), the headings of the Available list, and the business applications. No connector app is named here: which
        connector feeds a dashboard is said by the dashboards themselves (a need's ``connect_app``)."""
        groups = {k: {"title": g["title"], "note": g["note"].format(app=_Product())} for k, g in GROUPS.items()}
        return {"storage_note": STORAGE_NOTE.format(app=_Product()), "connector_note": CONNECTOR_NOTE.format(app=_Product()),
                "groups": groups, "business_apps": self.business_rows()}

    def activity(self) -> List[Dict[str, Any]]:
        return [{"id": f"app-connection:{e.get('id', '')}", "time": self._when(e.get("at")), "text": str(e.get("text", "")), "source_runtime": "connector",
                 "source_refs": [f"app:{e.get('provider', '')}"]} for e in reversed(self.events())]

    # dashboards
    def dashboard_client(self, sid: str) -> Any:
        """A client for a dashboards source from the stored connection, or None. Built per read: the credential is read through the
        broker for it and not kept by this service."""
        app = DASHBOARD_SOURCES.get(sid)
        if app is None or not self.has(app):
            return None
        f = self.fields(app)
        if not f:
            return None
        base = _base(f)
        if address_problem(base):
            return None
        if app == "twenty":
            from agentic_os.integrations.twenty import TwentyClient  # noqa: PLC0415
            return TwentyClient(base_url=base, api_key=f.get("api_key", ""))
        if app == "erpnext":
            from agentic_os.integrations.erpnext import ErpnextClient  # noqa: PLC0415
            return ErpnextClient(base_url=base, api_key=f.get("api_key", ""), api_secret=f.get("api_secret", ""))
        if app == "chatwoot":
            from agentic_os.integrations.chatwoot import ChatwootClient  # noqa: PLC0415
            account = chatwoot_account(f)
            if not account:                          # a configuration error, said as one: never a read of account 1
                raise ConnectionProblem(CHATWOOT_NO_ACCOUNT)
            return ChatwootClient(base_url=base, api_token=f.get("api_token", ""), account_id=account)
        if app == "lago":
            from agentic_os.integrations.lago import LagoClient  # noqa: PLC0415
            return LagoClient(base_url=base, api_key=f.get("api_key", ""))
        if app == "umami":
            from agentic_os.integrations.umami import UmamiClient  # noqa: PLC0415
            return UmamiClient(base_url=base, website_id=f.get("website_id", ""), username=f.get("username", ""), password=f.get("password", ""))
        if app == "listmonk":
            return {"url": base, "user": f.get("api_user", ""), "token": f.get("api_token", "")}
        if app == "postiz":
            from redevops_connectors.providers import POSTIZ_PUBLIC_API  # noqa: PLC0415
            api = (f.get("base_url") or POSTIZ_PUBLIC_API).rstrip("/")
            host = api[: -len("/public/v1")] if api.endswith("/public/v1") else api
            return {"url": host, "key": f.get("api_key") or f.get("access_token", "")} if not address_problem(host) else None
        return None


def build_desktop_connections(*, records_path: Optional[str] = None, credentials: Optional[Callable[[], Any]] = None,
                              transport_factory: Callable[[], Any] = default_transport, http: Any = None) -> AppConnections:
    """The service the desktop app mounts: the business applications the dashboards read, then the offered connector apps."""
    specs = business_specs(http) + connector_specs(transport_factory)
    return AppConnections(specs=specs, credentials=credentials or configured_credentials,
                          records_path=records_path if records_path is not None else default_records_path())


__all__ = ["AppConnections", "AppSpec", "BrokerVault", "ConnectionsError", "DASHBOARD_SOURCES", "DesktopVault", "FieldSpec", "GuardedTransport", "NOT_OFFERED",
           "OFFERED_CONNECTORS", "Verified", "address_problem", "build_desktop_connections", "business_specs", "configured_credentials",
           "connector_specs", "set_credentials_provider"]
