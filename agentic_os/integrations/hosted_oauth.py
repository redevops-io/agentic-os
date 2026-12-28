"""Hosted OAuth bootstrap — click-only Connect for a *served* deployment.

The three layers, made concrete (see the credentials guide §0.5):

1. **Provider registration** — a ReDevOps deployment registers ONE OAuth app per provider,
   once, out of band, and stores its ``client_id`` + ``client_secret`` in deployment secrets
   (here: env vars like ``SLACK_CLIENT_ID`` / ``SLACK_CLIENT_SECRET``). Not a user credential.
2. **Account authorization** — the user clicks *Connect* and approves on the provider's own
   consent screen; this module drives the two-step **hosted-callback** flow (the browser is not
   on the box, so no loopback):

       POST /api/apps/{provider}/connect/start   -> { authorize_url }   (browser goes there)
       GET  /api/apps/connect/callback?code&state -> exchange -> store -> verify -> CONNECTED

3. **Account configuration** — Sidekick/Missions. The fetched user token lands in a shared
   :class:`CredentialBroker`; :meth:`HostedConnect.resolver` exposes it as the ``<provider>:token``
   refs ``go_live`` already resolves, so a Connect immediately makes the capability usable.

The orchestration (session store keyed by CSRF ``state``, dispatch, the broker→``go_live``
resolver bridge) is pure and unit-tested with a fake session factory; the real connector wiring
is the lazy :meth:`HostedConnect.from_env` path (needs the ``[connectors]`` plugin + a registered
OAuth app). Never hardcodes "provider = human" — a provider that supports API activation would be
driven by the same start/callback with no code change.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

from .connect import ConnectOutcome
from .productivity import GOOGLE_DOCS_EDITOR, GOOGLE_SHEETS_EDITOR


def _dedup(scopes: Tuple[str, ...]) -> Tuple[str, ...]:
    """Union of scope URLs, first-seen order preserved."""
    seen: Dict[str, None] = {}
    for s in scopes:
        seen.setdefault(s, None)
    return tuple(seen)


#: The docs+sheets+drive.file union, taken verbatim from the W0 GOOGLE_* scope profiles so the
#: hosted Connect and the plane's scope profiles never drift apart.
_GOOGLE_DOCS_SHEETS_SCOPES: Tuple[str, ...] = _dedup(
    GOOGLE_DOCS_EDITOR.scopes + GOOGLE_SHEETS_EDITOR.scopes)

#: Microsoft Graph **delegated** scopes for the W2 workbook/drive App adapter. ``Files.ReadWrite``
#: covers the Excel workbook range + OneDrive file surfaces; ``User.Read`` lets the verify step
#: read the connected identity. NOTE the MS-vs-Google refresh-token distinction: Google receives a
#: refresh token via *authorize params* (``access_type=offline`` + ``prompt=consent``), whereas
#: Microsoft receives one from the ``offline_access`` **scope** — so it lives in ``scopes`` below,
#: not in ``authorize_params``.
_MICROSOFT_GRAPH_SCOPES: Tuple[str, ...] = ("Files.ReadWrite", "offline_access", "User.Read")


@dataclass(frozen=True)
class ProviderOAuthApp:
    """A ReDevOps-owned OAuth app for one provider — deployment config, never a user secret.

    ``authorize_params`` are extra query params a provider needs on the *authorize* URL (e.g.
    Google's ``access_type=offline`` + ``prompt=consent`` to receive a refresh token). They are
    carried here as deployment intent; whether the live consent link actually includes them
    depends on the connector's ``OAuthFlow`` supporting extra authorize params — see the note on
    :data:`KNOWN_OAUTH`.
    """

    provider: str
    client_id: str
    client_secret: str
    authorize_url: str
    token_url: str
    scopes: Tuple[str, ...]
    redirect_uri: str
    authorize_params: Dict[str, str] = field(default_factory=dict)
    #: how the client authenticates at the token endpoint: ``post`` (credentials in the form body; the default) or
    #: ``basic`` (HTTP Basic header; Intuit requires it).
    client_auth: str = "post"
    #: redirect query parameters the callback must forward to the session (QuickBooks ``realmId``).
    forward_params: Tuple[str, ...] = ()


#: OAuth endpoints + the client-cred env var names for the providers ReDevOps can host. Scopes
#: are the bot/read scopes the test Missions need; extend per provider as coverage grows.
#:
#: ``google`` scopes are a *tuple of individual scope URLs* — ``OAuthFlow.authorize_url``
#: space-joins them, which is exactly the OAuth2 scope-delimiter Google wants (unlike Slack v2's
#: single comma-joined element). The default union covers docs + sheets + ``drive.file`` (the
#: least-privilege editor scope), matching the W0 ``GOOGLE_DOCS_EDITOR`` / ``GOOGLE_SHEETS_EDITOR``
#: profiles.
#:
#: ``authorize_params`` for Google (``access_type=offline`` + ``prompt=consent``) is what returns
#: a *refresh* token. These are threaded onto the live consent link via
#: ``OAuth2Config.extra_authorize_params`` (redevops-connectors #11): ``from_env`` passes
#: ``app.authorize_params`` through, so the hosted Google flow returns a durable refresh token.
KNOWN_OAUTH: Dict[str, Dict[str, Any]] = {
    "slack": {
        "authorize_url": "https://slack.com/oauth/v2/authorize",
        "token_url": "https://slack.com/api/oauth.v2.access",
        # one comma-joined element so OAuthFlow's space-join keeps Slack-v2 commas
        "scopes": ("chat:write,channels:history,users:read",),
        "env_id": "SLACK_CLIENT_ID", "env_secret": "SLACK_CLIENT_SECRET",
    },
    "google": {
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        # individual scope URLs — OAuthFlow space-joins them (the OAuth2 default). A sensible
        # docs+sheets+drive.file union (imported from the W0 GOOGLE_* scope profiles).
        "scopes": _GOOGLE_DOCS_SHEETS_SCOPES,
        "env_id": "GOOGLE_CLIENT_ID", "env_secret": "GOOGLE_CLIENT_SECRET",
        # needed for Google to return a refresh token (see the module note above)
        "authorize_params": {"access_type": "offline", "prompt": "consent"},
    },
    "hubspot": {
        "authorize_url": "https://app.hubspot.com/oauth/authorize",
        # host as written in the official OAuth v3 guide (the REST API itself is api.hubapi.com)
        "token_url": "https://api.hubspot.com/oauth/v3/token",
        # READ-ONLY at connect: the minimum for the deal-to-cash check. Write-back (crm.objects.deals.write) is a separate consent the operator
        # grants only when it is switched on, through a private app the customer creates (docs/connectors/hubspot-deal-to-cash.md).
        # Kept equal to redevops_connectors.providers.hubspot.SCOPES_READ (a test asserts it). OAuthFlow space-joins the tuple.
        "scopes": ("crm.objects.deals.read", "crm.objects.contacts.read", "crm.objects.companies.read",
                   "crm.objects.line_items.read", "crm.objects.invoices.read"),
        "env_id": "HUBSPOT_CLIENT_ID", "env_secret": "HUBSPOT_CLIENT_SECRET",
        # optional scopes are dropped by HubSpot when the account lacks them: read the granted scopes from the token response
        "authorize_params": {"optional_scope": "crm.objects.commercepayments.read crm.schemas.deals.read"},
    },
    "microsoft": {
        "authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        # individual Graph delegated scopes — OAuthFlow space-joins them (the OAuth2 default).
        "scopes": _MICROSOFT_GRAPH_SCOPES,
        "env_id": "MICROSOFT_CLIENT_ID", "env_secret": "MICROSOFT_CLIENT_SECRET",
        # MS-vs-Google refresh-token distinction: Google threads access_type=offline+prompt=consent
        # as authorize *params*; Microsoft returns a refresh token from the ``offline_access``
        # *scope* (already in scopes above), so authorize_params need only nudge account choice.
        "authorize_params": {"prompt": "select_account"},
    },
    "quickbooks": {
        # Intuit: authorization-code flow; the refresh token is returned for the accounting scope with no extra
        # authorize parameter. Two differences from the providers above: the token endpoint wants HTTP **Basic** client
        # authentication, and the company (realm) id arrives only as ``realmId`` on the redirect, so it is forwarded.
        "authorize_url": "https://appcenter.intuit.com/connect/oauth2",
        "token_url": "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer",
        "scopes": ("com.intuit.quickbooks.accounting",),
        "env_id": "QUICKBOOKS_CLIENT_ID", "env_secret": "QUICKBOOKS_CLIENT_SECRET",
        "client_auth": "basic", "forward_params": ("realmId",),
    },
}

#: Redirect parameters a callback may forward, with the only shape each may take (anything else is dropped, never passed on).
_FORWARDABLE: Dict[str, str] = {"realmId": r"^\d{1,20}$"}


def clean_forwarded(params: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Keep only allow-listed redirect parameters whose value has the expected shape."""
    import re
    out: Dict[str, str] = {}
    for k, v in (params or {}).items():
        pat = _FORWARDABLE.get(k)
        if pat and isinstance(v, str) and re.match(pat, v):
            out[k] = v
    return out


def oauth_apps_from_env(base_url: str, env: Optional[Dict[str, str]] = None) -> Dict[str, ProviderOAuthApp]:
    """Build the OAuth apps for every known provider whose client_id/secret are in the env. The
    redirect URI is this deployment's own hosted callback (``{base_url}/api/apps/connect/callback``)."""
    import os
    env = env if env is not None else dict(os.environ)
    redirect = base_url.rstrip("/") + "/api/apps/connect/callback"
    apps: Dict[str, ProviderOAuthApp] = {}
    for provider, spec in KNOWN_OAUTH.items():
        cid, secret = env.get(spec["env_id"], ""), env.get(spec["env_secret"], "")
        if cid and secret:
            apps[provider] = ProviderOAuthApp(
                provider=provider, client_id=cid, client_secret=secret,
                authorize_url=spec["authorize_url"], token_url=spec["token_url"],
                scopes=tuple(spec["scopes"]), redirect_uri=redirect,
                authorize_params=dict(spec.get("authorize_params", {})),
                client_auth=str(spec.get("client_auth", "post")), forward_params=tuple(spec.get("forward_params", ())))
    return apps


# A session is any object with ``start() -> {authorize_url, state}`` and
# ``complete(code, state) -> ConnectOutcome`` (redevops_connectors-shaped HostedConnectSession).
SessionFactory = Callable[[str], Any]


@dataclass
class HostedConnect:
    """Runs the served-app Connect flow across registered OAuth apps.

    ``session_factory(provider)`` builds a fresh hosted session; inject a fake in tests, or use
    :meth:`from_env` for the real connector-backed one. ``connected`` maps a connected provider
    to the ``CredentialRef`` its fetched token was stored under.
    """

    session_factory: SessionFactory
    providers: Tuple[str, ...] = ()
    _sessions: Dict[str, Tuple[str, Any, float, str]] = field(default_factory=dict)   # state -> (provider, session, started_at)
    ttl_s: float = 600.0                                                   # a pending Connect expires after this
    max_per_principal: int = 8                                             # pending sessions one initiator may hold
    max_pending: int = 64                                                  # hard cap on concurrent pending sessions
    clock: Callable[[], float] = time.monotonic
    _lock: Any = field(default_factory=threading.Lock)
    _connected: Dict[str, str] = field(default_factory=dict)              # provider -> credential_ref
    broker: Any = None                                                    # shared token store (for resolver)
    _forward: Dict[str, Tuple[str, ...]] = field(default_factory=dict)    # provider -> redirect params to forward
    _client_secrets: Dict[str, str] = field(default_factory=dict, repr=False)   # provider -> OAuth client secret (in memory)

    def available(self, provider: str) -> bool:
        return provider in self.providers

    def start(self, provider: str, principal: str = "") -> Dict[str, str]:
        """Begin a Connect. ``principal`` identifies the (authenticated) initiator for the per-initiator quota.
        A UI must send the bearer token on this call; the later provider redirect carries only the one-shot state."""
        if not self.available(provider):
            raise KeyError(f"no hosted OAuth app registered for {provider!r} "
                           f"(set its client_id/secret in deployment secrets)")
        with self._lock:
            self._expire()
            if len(self._sessions) >= self.max_pending:
                raise RuntimeError("too many pending Connect sessions; retry later")
            if sum(1 for e in self._sessions.values() if e[3] == principal) >= self.max_per_principal:
                raise RuntimeError("too many pending Connect sessions for this caller; retry later")
            session = self.session_factory(provider)
            started = session.start()
            self._sessions[started["state"]] = (provider, session, self.clock(), principal)
            return started

    def _expire(self) -> None:
        cutoff = self.clock() - self.ttl_s
        for st in [k for k, e in self._sessions.items() if e[2] < cutoff]:
            self._sessions.pop(st, None)

    def callback(self, code: str, state: str, extra: Optional[Dict[str, str]] = None) -> ConnectOutcome:
        """``extra`` = redirect query parameters the provider added (QuickBooks ``realmId``). Only allow-listed names of
        the expected shape, and only for a provider that asked for them, reach the session."""
        # A state exists only if an authenticated start minted it; it is one-shot and expires.
        with self._lock:
            self._expire()
            entry = self._sessions.pop(state, None)
        if entry is None:
            return ConnectOutcome("", "NOT_CONNECTED", False, detail="unknown or expired state")
        provider, session = entry[0], entry[1]
        fwd = {k: v for k, v in clean_forwarded(extra).items() if k in self._forward.get(provider, ())}
        outcome = session.complete(code, state, extra=fwd) if fwd else session.complete(code, state)
        if outcome.connected and outcome.credential_ref:
            with self._lock:
                self._connected[provider] = outcome.credential_ref
        return outcome

    def connected_providers(self) -> Tuple[str, ...]:
        return tuple(sorted(self._connected))

    def resolver(self) -> "_BrokerResolver":
        """A SecretResolver that maps ``<provider>:token`` → the token this flow fetched, so
        ``go_live`` (which resolves those refs) uses hosted-connected credentials directly."""
        return _BrokerResolver(self.broker, dict(self._connected), dict(self._client_secrets))

    @classmethod
    def from_env(cls, base_url: str, *, broker: Optional[Any] = None,
                 env: Optional[Dict[str, str]] = None) -> "HostedConnect":
        """The real path: lazily wire redevops-connectors (OAuthFlow + verify_setup + the adapter
        factory) into a session factory, over a shared in-memory broker."""
        try:
            from redevops_connectors import OAuth2Config, OAuthFlow, UrllibTransport, verify_setup
            from redevops_connectors.connect_flow import InMemoryCredentialBroker
        except ImportError as e:  # pragma: no cover — only without the extra
            raise ImportError("hosted OAuth needs the connector plugin: "
                              "pip install 'agentic-os[connectors]'") from e
        from .connect import HostedConnectSession
        from .live import default_adapter_factory

        apps = oauth_apps_from_env(base_url, env=env)
        shared = broker or InMemoryCredentialBroker()

        def factory(provider: str) -> HostedConnectSession:
            app = apps[provider]
            oauth = OAuth2Config(provider=provider, authorize_url=app.authorize_url,
                                 token_url=app.token_url, client_id=app.client_id,
                                 client_secret_ref=f"{provider}:client", scopes=app.scopes,
                                 redirect_uri=app.redirect_uri,
                                 extra_authorize_params=dict(app.authorize_params))
            csr = _StaticResolver({f"{provider}:client": {"client_secret": app.client_secret}})
            if app.client_auth == "basic":
                try:
                    from redevops_connectors.providers import QuickBooksOAuthFlow as _BasicFlow
                except ImportError as e:  # pragma: no cover — an older connectors release
                    raise ImportError(f"{provider} needs a redevops-connectors release with QuickBooksOAuthFlow "
                                      "(Basic client authentication at the token endpoint)") from e
                flow = _BasicFlow(config=oauth, resolver=csr, transport=UrllibTransport())
            else:
                flow = OAuthFlow(config=oauth, resolver=csr, transport=UrllibTransport())

            def build_adapter(ref: str, _resolver: Any) -> Any:
                # Resolve the provider's live adapter against the freshly-stored token.
                # write-through for a rotating refresh token (QuickBooks): a rotated token must land in the broker, not in a
                # throw-away copy, or the next refresh would present a dead one.
                mapped = _AliasResolver(shared.resolver, {f"{provider}:token": ref},
                                        {f"{provider}:client": {"client_secret": app.client_secret}})
                return default_adapter_factory(mapped)[provider]()

            return HostedConnectSession(provider=provider, flow=flow, broker=shared,
                                        build_adapter=build_adapter, verify=verify_setup)

        return cls(session_factory=factory, providers=tuple(apps), broker=shared,
                   _forward={p: a.forward_params for p, a in apps.items() if a.forward_params},
                   _client_secrets={p: a.client_secret for p, a in apps.items() if a.client_auth == "basic"})


@dataclass
class _StaticResolver:
    material: Dict[str, Dict[str, str]]

    def resolve(self, ref: str) -> Dict[str, str]:
        if ref not in self.material:
            raise KeyError(f"no material for {ref!r}")
        return self.material[ref]


class _AliasResolver:
    """Maps requested refs onto stored ones (``quickbooks:token`` -> the broker's ref), adds fixed material (the client
    secret), and WRITES THROUGH ``put`` so a rotated refresh token is persisted where it was read."""

    def __init__(self, inner: Any, aliases: Dict[str, str], fixed: Dict[str, Dict[str, str]]):
        self._inner, self._aliases, self._fixed = inner, dict(aliases), dict(fixed)

    def resolve(self, ref: str) -> Dict[str, str]:
        if ref in self._fixed:
            return dict(self._fixed[ref])
        return dict(self._inner.resolve(self._aliases.get(ref, ref)))

    def put(self, ref: str, material: Dict[str, str]) -> None:
        put = getattr(self._inner, "put", None)
        if put is None:
            raise OSError("this credential store cannot persist a rotated refresh token")
        put(self._aliases.get(ref, ref), material)


@dataclass
class _BrokerResolver:
    """Resolves ``<provider>:token`` to the broker material stored for that provider's connect (and, for providers that
    authenticate the client themselves, ``<provider>:client`` to the app's client secret). ``put`` writes through."""

    broker: Any
    connected: Dict[str, str]
    client_secrets: Dict[str, str] = field(default_factory=dict, repr=False)

    def resolve(self, ref: str) -> Dict[str, str]:
        provider, _, kind = ref.partition(":")
        if kind == "client" and provider in self.client_secrets:
            return {"client_secret": self.client_secrets[provider]}
        cref = self.connected.get(provider)
        if not cref or self.broker is None:
            raise KeyError(f"{provider} not connected via hosted OAuth")
        return dict(self.broker.resolver.resolve(cref))

    def put(self, ref: str, material: Dict[str, str]) -> None:
        provider = ref.split(":", 1)[0]
        cref = self.connected.get(provider)
        put = getattr(getattr(self.broker, "resolver", None), "put", None)
        if not cref or put is None:
            raise OSError("this credential store cannot persist a rotated refresh token")
        put(cref, material)
