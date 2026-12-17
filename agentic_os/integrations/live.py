"""Optional live wiring — register real ``redevops-connectors`` adapters and run a
ConnectPlan against live providers.

This is the ONE place agentic-os reaches for the connector package, and it does so
**lazily**: importing ``agentic_os.integrations`` never imports ``redevops_connectors``,
so the base install stays free of it (the plan's "provider dependencies install on
demand"). Install the plugin with ``pip install 'agentic-os[connectors]'``.

Credentials come from a ``SecretResolver``. :class:`EnvSecretResolver` reads the
conventional per-provider access-token env var (broker-backed in a real deployment). A
call only reaches a provider once you run it with a live transport — and a live call needs
a real access token (a Slack ``xoxb-…`` bot token, not a ``xoxe.`` rotation token).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from .connect_plan import ConnectPlan
from .microsoft_app import microsoft_docs_adapter
from .execution import (
    AdapterRegistry,
    ConnectReceipt,
    Explanation,
    MissionRun,
    connect_providers,
    explain,
    run_test_mission,
)

#: provider id → env var carrying that provider's access token.
PROVIDER_TOKEN_ENV: Dict[str, str] = {
    "slack": "SLACK_BOT_TOKEN",
    "gmail": "GOOGLE_ACCESS_TOKEN",
    "google_calendar": "GOOGLE_ACCESS_TOKEN",
    "hubspot": "HUBSPOT_ACCESS_TOKEN",
    "stripe": "STRIPE_API_KEY",
    "klaviyo": "KLAVIYO_API_KEY",
    "ayrshare": "AYRSHARE_API_KEY",
    "blotato": "BLOTATO_API_KEY",
    "postiz": "POSTIZ_API_KEY",
    "whatsapp_business": "WHATSAPP_ACCESS_TOKEN",
    "microsoft": "MICROSOFT_ACCESS_TOKEN",
    # QuickBooks is not a bearer-token provider: the long-lived secret is a ROTATING refresh token (see EnvSecretResolver).
    "quickbooks": "QUICKBOOKS_REFRESH_TOKEN",
    "shopify": "SHOPIFY_ACCESS_TOKEN",       # read-only payouts; the shop host comes from SHOPIFY_SHOP (not a secret)
}


@dataclass
class EnvSecretResolver:
    """Resolves ``"<provider>:token"`` refs to an access token from the environment. The
    material is read at the moment of use and never stored on an adapter or logged."""

    env: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    extra: Dict[str, Dict[str, str]] = field(default_factory=dict)

    def resolve(self, ref: str) -> Mapping[str, str]:
        if ref in self.extra:
            return self.extra[ref]
        provider = ref.split(":", 1)[0]
        if provider == "quickbooks":
            return self._quickbooks(ref)
        var = PROVIDER_TOKEN_ENV.get(provider, "")
        token = self.env.get(var, "") if var else ""
        if not token:
            raise KeyError(
                f"no access token for {ref!r}"
                + (f" — set ${var}" if var else " — unknown provider"))
        return {"access_token": token}

    def _quickbooks(self, ref: str) -> Mapping[str, str]:
        """``quickbooks:client`` -> the OAuth client secret; ``quickbooks:token`` -> the BOOTSTRAP refresh token and realm
        id (first run only: Intuit rotates the refresh token on every refresh, and the rotated one is persisted by the
        adapter's token store, not here — this resolver is read-only)."""
        if ref in self.extra:
            return self.extra[ref]
        if ref.endswith(":client"):
            secret = self.env.get("QUICKBOOKS_CLIENT_SECRET", "")
            if not secret:
                raise KeyError(f"no client secret for {ref!r} — set $QUICKBOOKS_CLIENT_SECRET")
            return {"client_secret": secret}
        refresh, realm = self.env.get("QUICKBOOKS_REFRESH_TOKEN", ""), self.env.get("QUICKBOOKS_REALM_ID", "")
        if not refresh:
            raise KeyError(f"no refresh token for {ref!r} — set $QUICKBOOKS_REFRESH_TOKEN (first run) or connect")
        return {"refresh_token": refresh, **({"realm_id": realm} if realm else {})}


#: A factory maps a provider id → a zero-arg builder that returns a live adapter.
AdapterFactory = Callable[[Any], Dict[str, Callable[[], Any]]]


def default_adapter_factory(resolver: Any, *, transport: Optional[object] = None) -> Dict[str, Callable[[], Any]]:
    """Lazily import ``redevops-connectors`` and return per-provider adapter builders,
    each wired to a live :class:`UrllibTransport` and ``resolver``. Raises a clear error
    if the ``[connectors]`` extra is not installed."""
    try:
        from redevops_connectors import UrllibTransport
        from redevops_connectors.providers import (
            AyrshareAdapter, BlotatoAdapter, GmailAdapter, GoogleCalendarAdapter,
            HubSpotAdapter, KlaviyoAdapter, PostizAdapter, SlackAdapter, StripeAdapter,
            WhatsAppAdapter,
        )
    except ImportError as e:  # pragma: no cover — exercised only without the extra
        raise ImportError(
            "live provider adapters require the connector plugin: "
            "pip install 'agentic-os[connectors]'") from e
    tp = transport or UrllibTransport()

    def _ref(provider: str) -> str:
        return f"{provider}:token"

    builders = _core_builders(tp, resolver, _ref)
    qb = _quickbooks_builder(tp, resolver, _ref)
    if qb is not None:                      # absent when the installed connectors release predates QuickBooks
        builders["quickbooks"] = qb
    sh = _shopify_builder(tp, resolver, _ref)
    if sh is not None:                      # absent when the installed connectors release predates Shopify
        builders["shopify"] = sh
    return builders


def _core_builders(tp: Any, resolver: Any, _ref: Callable[[str], str]) -> Dict[str, Callable[[], Any]]:
    from redevops_connectors.providers import (
        AyrshareAdapter, BlotatoAdapter, GmailAdapter, GoogleCalendarAdapter,
        HubSpotAdapter, KlaviyoAdapter, PostizAdapter, SlackAdapter, StripeAdapter,
        WhatsAppAdapter,
    )
    return {
        "slack": lambda: SlackAdapter(transport=tp, resolver=resolver, credential_ref=_ref("slack")),
        "klaviyo": lambda: KlaviyoAdapter(transport=tp, resolver=resolver, credential_ref=_ref("klaviyo")),
        "ayrshare": lambda: AyrshareAdapter(transport=tp, resolver=resolver, credential_ref=_ref("ayrshare")),
        "blotato": lambda: BlotatoAdapter(transport=tp, resolver=resolver, credential_ref=_ref("blotato")),
        "postiz": lambda: PostizAdapter(transport=tp, resolver=resolver, credential_ref=_ref("postiz"),
                                        base_url=os.environ.get("POSTIZ_BASE_URL") or None),
        "gmail": lambda: GmailAdapter(transport=tp, resolver=resolver, credential_ref=_ref("gmail")),
        "google_calendar": lambda: GoogleCalendarAdapter(
            transport=tp, resolver=resolver, credential_ref=_ref("google_calendar")),
        "whatsapp_business": lambda: WhatsAppAdapter(
            transport=tp, resolver=resolver, credential_ref=_ref("whatsapp_business"),
            phone_number_id=os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")),
        "hubspot": lambda: HubSpotAdapter(transport=tp, resolver=resolver, credential_ref=_ref("hubspot")),
        "stripe": _stripe_builder(StripeAdapter, tp, resolver, _ref),
        # Microsoft 365 workbook/drive documents adapter: self-contained (stdlib urllib), no network at
        # construction; with no access token every call fails closed ("no access token").
        "microsoft": lambda: microsoft_docs_adapter(resolver, credential_ref=_ref("microsoft")),
    }


def _stripe_builder(adapter_cls: Any, tp: Any, resolver: Any, _ref: Callable[[str], str],
                    env: Optional[Mapping[str, str]] = None) -> Callable[[], Any]:
    """The Stripe adapter builder. The adapter it puts in the registry is built WITHOUT a refund pin store: it reads (charges, payouts,
    balance transactions), and a raw ``billing.refund.execute`` through it is refused by the adapter (``pin_store_required``), so holding
    the registry is not a way to move money. For each registry adapter it registers an ARMED twin (same transport and credential, the
    deployment's ONE shared ``SqlitePinStore``) that only the kernel's financial path (:class:`.financial.FinancialActions`) builds and
    uses, and only once the refund state file exists. Nothing here creates refund state or falls back to a temporary file; an unusable
    location (missing, unreadable, insecure) refuses refunds only, never the other Stripe capabilities or other providers."""
    import sqlite3  # noqa: PLC0415

    from .financial import (FinancialActionRefused, _register_refund_twin, hardened_stripe_available,  # noqa: PLC0415
                            refund_pin_store_path, shared_refund_pin_store)

    def build() -> Any:
        ad = adapter_cls(transport=tp, resolver=resolver, credential_ref=_ref("stripe"))
        if hardened_stripe_available():
            try:
                path = refund_pin_store_path(env)
            except FinancialActionRefused:          # a relative location: no twin, so every refund is refused
                path = None
            if path:
                def armed() -> Any:
                    try:
                        store = shared_refund_pin_store(path=path)
                    except (FinancialActionRefused, OSError, sqlite3.Error):
                        return ad                   # not bound to the ledger: the financial path refuses it
                    return adapter_cls(transport=tp, resolver=resolver, credential_ref=_ref("stripe"), pin_store=store)
                try:
                    _register_refund_twin(ad, armed)
                except TypeError:
                    pass
        return ad
    return build


def _shopify_builder(tp: Any, resolver: Any, _ref: Callable[[str], str]) -> Optional[Callable[[], Any]]:
    """The Shopify (read-only payouts) adapter builder, or ``None`` when the installed connectors release has no such adapter.

    Shopify ships in a later redevops-connectors release than the one older installs pin: it is offered only when the installed package
    has it, so an older connectors build keeps working exactly as before. The shop host comes from SHOPIFY_SHOP (not a secret)."""
    try:
        from redevops_connectors.providers import ShopifyAdapter
    except ImportError:
        return None
    return lambda: ShopifyAdapter(transport=tp, resolver=resolver, credential_ref=_ref("shopify"),
                                  shop=os.environ.get("SHOPIFY_SHOP", ""))


def _quickbooks_builder(tp: Any, resolver: Any, _ref: Callable[[str], str],
                        env: Optional[Mapping[str, str]] = None) -> Optional[Callable[[], Any]]:
    """The QuickBooks Online adapter builder, or ``None`` when the installed connectors release has no such adapter.

    Wiring: environment (sandbox|production), realm and client id from ``QUICKBOOKS_*``; the six account ids for the
    clearing entry from ``QUICKBOOKS_ACCOUNT_*`` (a missing or invalid set leaves the adapter read-only: it refuses the
    write); the rotating refresh token persisted in an owner-only file (``QUICKBOOKS_TOKEN_STORE_PATH``), seeded on the
    first run from the resolver's bootstrap refresh token. Nothing here reads or prints a credential."""
    try:
        from redevops_connectors.providers import QuickBooksAdapter
        from redevops_connectors.providers import quickbooks_core as qcore
    except ImportError:
        return None
    e = os.environ if env is None else env

    def build() -> Any:
        environment = e.get("QUICKBOOKS_ENVIRONMENT", "sandbox")
        realm = e.get("QUICKBOOKS_REALM_ID", "")
        try:
            accounts: Optional[Any] = qcore.Accounts(
                bank=e.get("QUICKBOOKS_ACCOUNT_BANK", ""), clearing=e.get("QUICKBOOKS_ACCOUNT_CLEARING", ""),
                fees=e.get("QUICKBOOKS_ACCOUNT_FEES", ""), refunds=e.get("QUICKBOOKS_ACCOUNT_REFUNDS", ""),
                dispute_hold=e.get("QUICKBOOKS_ACCOUNT_DISPUTE_HOLD", ""), adjustment=e.get("QUICKBOOKS_ACCOUNT_ADJUSTMENT", ""))
        except qcore.QboError:
            accounts = None
        path = e.get("QUICKBOOKS_TOKEN_STORE_PATH") or os.path.join(
            os.path.expanduser("~"), ".config", "redevops", f"quickbooks-{environment}-{realm or 'default'}.json")
        store = _SeededFileStore(qcore.FileTokenStore(path), lambda: dict(resolver.resolve(_ref("quickbooks"))))
        return QuickBooksAdapter(transport=tp, resolver=resolver, credential_ref=_ref("quickbooks"),
                                 client_id=e.get("QUICKBOOKS_CLIENT_ID", ""), client_secret_ref="quickbooks:client",
                                 realm_id=realm, environment=environment, accounts=accounts, token_store=store)
    return build


class _SeededFileStore:
    """A token store that reads the owner-only file and, only while the file does not exist yet, the bootstrap record
    (``refresh_token`` + ``realm_id``) the resolver holds. Every save goes to the file. Duck-typed to the core's
    ``TokenStore`` (``load`` / ``save``)."""

    def __init__(self, file_store: Any, seed: Callable[[], Mapping[str, Any]]):
        self._f, self._seed = file_store, seed

    def load(self) -> Optional[Dict[str, Any]]:
        rec = self._f.load()
        if rec:
            return rec
        try:
            seed = dict(self._seed())
        except KeyError:
            return None
        rec = {k: v for k, v in seed.items() if k in ("refresh_token", "realm_id")}
        if not rec.get("realm_id") and seed.get("account_ref"):       # a hosted Connect stores the realm as account_ref
            rec["realm_id"] = seed["account_ref"]
        return rec or None

    def save(self, record: Mapping[str, Any]) -> None:
        self._f.save(record)


def live_reconciliation_providers(*, env: Optional[Mapping[str, str]] = None, approval: Optional[Callable[[str, str], bool]] = None,
                                  invoice_refs: Optional[Mapping[str, str]] = None, request: Optional[Callable] = None) -> Tuple[Any, Any]:
    """``(stripe, quickbooks)`` as :class:`IntegrationProvider` objects for ``run_payout_reconciliation(stripe, bank, quickbooks, po)``.

    These are the agentic-os providers (no ``redevops-connectors`` import): Stripe GET-only with a restricted key from
    ``STRIPE_API_KEY``, QuickBooks from ``QUICKBOOKS_*`` with the clearing write behind ``approval(action, fingerprint)``
    (default: deny everything). ``invoice_refs`` links Stripe charge/refund/dispute source ids to invoice numbers.
    ``request`` injects the HTTP function for both (tests)."""
    from ..integration.providers import QuickBooksIntegrationProvider, StripePayoutsProvider
    from ..integration.providers.quickbooks import deny_all
    e = dict(os.environ) if env is None else dict(env)
    kw = {"request": request} if request is not None else {}
    stripe = StripePayoutsProvider(e.get("STRIPE_API_KEY", ""), api_version=e.get("STRIPE_API_VERSION") or None,
                                   invoice_refs=invoice_refs,
                                   allow_test_secret_key=str(e.get("STRIPE_ALLOW_TEST_SECRET_KEY", "")).strip().lower() in ("1", "true", "yes"),
                                   **kw)
    qbo = QuickBooksIntegrationProvider.from_env(env=e, approval=approval or deny_all, **kw)
    return stripe, qbo


def live_registry(providers: Tuple[str, ...], *, resolver: Any,
                  factory: Optional[AdapterFactory] = None) -> AdapterRegistry:
    """Build an :class:`AdapterRegistry` holding a live adapter for each requested provider
    that has a builder. A provider with no builder is simply absent (the run then reports
    it as un-adaptered rather than failing to construct)."""
    builders = (factory or default_adapter_factory)(resolver)
    registry = AdapterRegistry()
    for provider in providers:
        build = builders.get(provider)
        if build is not None:
            registry.register(build())
    return registry


def go_live(
    plan: ConnectPlan, *, resolver: Any,
    requests: Optional[Mapping[str, Mapping[str, Any]]] = None,
    factory: Optional[AdapterFactory] = None,
) -> Tuple[Tuple[ConnectReceipt, ...], Optional[MissionRun], Explanation]:
    """Run a ConnectPlan against live providers: build the registry, connect each provider,
    then (if the plan is connectable) run the governed test Mission. Returns
    ``(connect_receipts, mission_run_or_None, explanation)``."""
    providers = tuple(sorted({s.provider for s in plan.connect_steps}))
    registry = live_registry(providers, resolver=resolver, factory=factory)
    receipts = connect_providers(
        plan, registry, credential_refs={p: f"{p}:token" for p in providers})
    run = run_test_mission(plan, registry, requests=requests) if plan.connectable else None
    return receipts, run, explain(plan, run)
