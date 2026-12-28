"""Provider slots for the cross-provider deal-to-cash workflow: HubSpot (CRM), Stripe (processor), one accounting backend.

Each slot has exactly one of two implementations behind the same small surface, chosen by configuration:

  FIXTURE  the synthetic :mod:`.xprov_world` served by an in-memory double (the parity harness's fake QuickBooks / Xero / Business Central /
           ERPNext, or the reference ledger). Nothing leaves the process. Results say the code honours the contract; they are NOT evidence
           about the real service.
  LIVE     the real provider through its existing connector (``HubSpotDealSource``, ``StripePayoutsProvider``, ``QuickBooksIntegrationProvider``
           ...), built only when its credentials are in the environment, and ALWAYS wrapped in the provider data-use gate
           (:class:`GatedProvider`): every call asks ``DataUseGate.check_invoke`` first, and the clearing write also asks ``check_export``.
           A capability the registry does not know is denied; so is an agent-registration or conditions gap. The gate is never bypassed to
           make a live run succeed.

Verification levels (the honest ones, kept in :data:`SLOT_LEVELS`): ``FIXTURE`` | ``LIVE-CAPABLE`` (a live code path exists, never run against the
service) | ``LIVE-VERIFIED`` (run against a real account, evidence recorded). Today only HubSpot has any live verification (the developer test
account, 2026-12-12); every other slot is FIXTURE or LIVE-CAPABLE.

Credentials are read from the environment at the moment a live slot is built and are never stored on a report, a receipt or an exception.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..integrations.business import DataUseGate, Tagged
from ..integrations.business.contracts import Contact
from ..integrations.business.deal_to_cash import Deal
from ..integrations.business.normalize import normalize
from ..integrations.business.xprov_identity import Rec, parse_tags
from . import accounting_contract as ac
from .contracts import Observation
from .provider import ActionResult, IntegrationError, IntegrationErrorCode, IntegrationProvider, ProviderHealth
from .xprov_world import World

FIXTURE, LIVE_CAPABLE, LIVE_VERIFIED = "FIXTURE", "LIVE-CAPABLE", "LIVE-VERIFIED"

#: slot -> (provider, level when running LIVE, what that level rests on). The fixture level is always FIXTURE.
SLOT_LEVELS: Dict[str, Tuple[str, str]] = {
    "hubspot": (LIVE_VERIFIED, "the configured developer test account (DEVELOPER_TEST) only, 2026-12-12: the read paths and the approved deal-property write. "
                               "Not a customer tenant; not the OAuth path."),
    "stripe": (LIVE_CAPABLE, "payout/balance reader (StripePayoutsProvider) and a GET-only charge/refund/dispute/customer reader exist; neither has run "
                             "against Stripe. The charge reader needs registry rows that do not exist yet, so the data-use gate denies it."),
    "quickbooks": (LIVE_CAPABLE, "QuickBooksIntegrationProvider.from_env; the Intuit sandbox has never been run."),
    "xero": (LIVE_CAPABLE, "XeroIntegrationProvider.from_env exists; no hosted OAuth wiring; never run."),
    "business-central": (LIVE_CAPABLE, "BusinessCentralIntegrationProvider.from_env exists; never run."),
    "erpnext": (LIVE_CAPABLE, "ErpnextAccountingProvider + the governed books poster; no ERPNext site has been run."),
    "reference-ledger": (FIXTURE, "in-memory executable specification of the accounting contract; not a product and never live."),
}

#: environment variables whose presence means "credentials exist" for a live slot (all required).
LIVE_ENV: Dict[str, Tuple[Tuple[str, ...], ...]] = {      # each inner tuple is an ANY-OF group; every group must be satisfied
    "hubspot": (("HUBSPOT_ACCESS_TOKEN", "HUBSPOT_SERVICE_KEY"),),
    "stripe": (("STRIPE_API_KEY",),),
    "quickbooks": (("QUICKBOOKS_REALM_ID",), ("QUICKBOOKS_CLIENT_ID",), ("QUICKBOOKS_CLIENT_SECRET",),
                   ("QUICKBOOKS_REFRESH_TOKEN", "QUICKBOOKS_TOKEN_STORE_PATH")),
    "xero": (("XERO_TENANT_ID",), ("XERO_CLIENT_ID",), ("XERO_CLIENT_SECRET",)),
    "business-central": (("BC_COMPANY_ID",), ("BC_TENANT_ID", "BC_CONTAINER_URL")),
    "erpnext": (("ERPNEXT_URL",), ("ERPNEXT_API_KEY",), ("ERPNEXT_API_SECRET",), ("BOOKS_PAYOUT_ACCOUNTS",)),
}

#: the HubSpot portal a live run may read is a developer TEST account named by configuration, never by code. There is no default: with
#: ``REDEVOPS_HUBSPOT_ALLOWED_PORTAL`` unset the live slot refuses to run. ``REDEVOPS_HUBSPOT_FORBIDDEN_PORTALS`` (comma separated) lists
#: portals that are refused even if they were named allowed. Anything else aborts before the first data call.
HUBSPOT_ALLOWED_PORTAL_ENV = "REDEVOPS_HUBSPOT_ALLOWED_PORTAL"
HUBSPOT_FORBIDDEN_PORTALS_ENV = "REDEVOPS_HUBSPOT_FORBIDDEN_PORTALS"
HUBSPOT_ALLOWED_TYPE = "DEVELOPER_TEST"


def hubspot_allowed_portal(env: Mapping[str, str]) -> str:
    """The configured allowed portal id; raises (naming the variable) when it is unset: there is no baked-in default."""
    pid = (env.get(HUBSPOT_ALLOWED_PORTAL_ENV) or "").strip()
    if not pid:
        raise SlotConfigError(f"hubspot live refuses to run: {HUBSPOT_ALLOWED_PORTAL_ENV} is not set (the developer test portal id the run may read); no data call was made")
    return pid


def hubspot_forbidden_portals(env: Mapping[str, str]) -> frozenset:
    return frozenset(p.strip() for p in (env.get(HUBSPOT_FORBIDDEN_PORTALS_ENV) or "").split(",") if p.strip())


class SlotConfigError(RuntimeError):
    """A live slot was asked for without its credentials, or a slot cannot be built. Carries variable NAMES only."""


def credentials_present(slot: str, env: Mapping[str, str]) -> bool:
    """True only for a slot that HAS a live path and whose variables are all set. A slot with no live path (the reference ledger) is never live."""
    return slot in LIVE_ENV and all(any(env.get(v) for v in group) for group in LIVE_ENV[slot])


def missing_credentials(slot: str, env: Mapping[str, str]) -> Tuple[str, ...]:
    return tuple(" | ".join(group) for group in LIVE_ENV.get(slot, ()) if not any(env.get(v) for v in group))


# ── the data-use gate around a live provider ─────────────────────────────────────────────────────────────
_ACCOUNTING_CAPS = {("read", "invoice"): "billing.invoice.read", ("search", "invoice"): "billing.invoice.read",
                    ("read", "payment"): "billing.payment.read", ("search", "payment"): "billing.payment.read",
                    ("read", "deposit"): "accounting.ledger.read", ("search", "deposit"): "accounting.ledger.read",
                    ("read", "journal_entry"): "accounting.ledger.read", ("search", "journal_entry"): "accounting.ledger.read",
                    ("verify", "journal_entry"): "accounting.ledger.read", ("create", "journal_entry"): "accounting.journal.create"}
_STRIPE_CAPS = {("read", "payout"): "billing.payout.read", ("search", "payout"): "billing.payout.read",
                ("read", "balance_transaction"): "billing.balance_transaction.list", ("search", "balance_transaction"): "billing.balance_transaction.list",
                ("verify", "payout"): "billing.payout.read", ("verify", "balance_transaction"): "billing.balance_transaction.list"}

_BASE_CONDITIONS = frozenset({"application_purpose_only", "internal_business_purpose_only"})


def gate_conditions(*, customer_authorised: bool, human_approved: bool = False) -> frozenset:
    c = set(_BASE_CONDITIONS)
    if customer_authorised:
        c.add("customer_authorised_connection")
    if human_approved:
        c.add("human_approved")
    return frozenset(c)


class GatedProvider:
    """An :class:`IntegrationProvider` whose every call is first judged by the provider data-use gate. A denied call raises
    :class:`DataUseDenied` BEFORE anything is sent; an operation with no capability mapping is refused (``permission_denied``).
    ``decisions`` keeps (capability, allowed, code) for the report; it holds no data."""

    def __init__(self, inner: IntegrationProvider, gate: DataUseGate, *, registry_name: str, caps: Mapping[Tuple[str, str], str],
                 customer_authorised: bool = False, channel: str = "direct", armed: Callable[[], bool] = lambda: False):
        self._inner, self._gate, self._reg, self._caps = inner, gate, registry_name, dict(caps)
        self._authorised, self._channel, self._armed = customer_authorised, channel, armed
        self.provider = getattr(inner, "provider", registry_name)
        self.decisions: List[Tuple[str, bool, str]] = []
        self._tags: List[Tagged] = []

    def _check(self, op: str, object_type: str, *, write: bool = False) -> str:
        cap = self._caps.get((op, object_type))
        if cap is None:
            raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, f"{self._reg}: no governed capability for {op} {object_type}")
        d = self._gate.check_invoke(self._reg, cap, channel=self._channel,
                                    conditions=gate_conditions(customer_authorised=self._authorised, human_approved=write and self._armed()),
                                    point=f"deal-to-cash-xprov:{op}:{object_type}")
        self.decisions.append((cap, d.allowed, d.code))
        self._gate.require(d)
        return cap

    def describe_capabilities(self) -> Tuple[str, ...]:
        return self._inner.describe_capabilities()

    def health(self) -> ProviderHealth:
        return self._inner.health()

    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        cap = self._check("read", object_type)
        obs = self._inner.read_object(object_type, external_id)
        if obs is not None:
            self._tags.append(self._gate.tag(self._reg, cap, dict(obs.normalized_fields), ref=external_id))
        return obs

    def search_objects(self, object_type: str, query: dict) -> List[Observation]:
        cap = self._check("search", object_type)
        out = self._inner.search_objects(object_type, query)
        self._tags.extend(self._gate.tag(self._reg, cap, dict(o.normalized_fields), ref=o.external_id) for o in out)
        return out

    def create_object(self, object_type: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        self._check("create", object_type, write=True)
        if self._tags:       # the write puts derived data into the customer's own books: the export check, as the HubSpot executor does
            subject = self._gate.derive(dict(fields), *self._tags, transform="deal-to-cash-xprov-clearing")
            d = self._gate.check_export(subject, destination_kind="customer_system", destination_id=self._reg,
                                        conditions=gate_conditions(customer_authorised=self._authorised, human_approved=self._armed()),
                                        point="deal-to-cash-xprov:clearing-export")
            self.decisions.append(("export:customer_system", d.allowed, d.code))
            self._gate.require(d)
        return self._inner.create_object(object_type, fields, idempotency_key=idempotency_key)

    def update_object(self, object_type: str, external_id: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, f"{self._reg}: this workflow performs no updates")

    def execute_action(self, capability: str, inputs: dict, *, idempotency_key: str = "") -> ActionResult:
        raise IntegrationError(IntegrationErrorCode.PERMISSION_DENIED, f"{self._reg}: this workflow performs no generic actions")

    def verify_action(self, object_type: str, external_id: str) -> Optional[Observation]:
        self._check("verify", object_type)
        return self._inner.verify_action(object_type, external_id)


class CountingProvider:
    """Delegates to a provider and counts the clearing writes it is sent (``write_calls``), so a replay can PROVE it sent none. ``fault`` (tests
    only) makes the next ``journal_entry`` create misbehave once: ``timeout_after_write`` (stored, then the reply is lost) or ``fail_before_write``
    (nothing stored, reply lost). A fault is a plain TimeoutError, not an IntegrationError: the engine must treat the outcome as unknown."""

    def __init__(self, inner: IntegrationProvider, *, fault: str = "") -> None:
        self._inner = inner
        self.provider = getattr(inner, "provider", "accounting")
        self.write_calls = 0
        self.fault = fault

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def create_object(self, object_type: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        if object_type == "journal_entry":
            self.write_calls += 1
            fault, self.fault = self.fault, ""
            if fault == "fail_before_write":
                raise TimeoutError("injected: the request never reached the provider")
            res = self._inner.create_object(object_type, fields, idempotency_key=idempotency_key)
            if fault == "timeout_after_write":
                raise TimeoutError("injected: the provider stored the entry but the reply was lost")
            return res
        return self._inner.create_object(object_type, fields, idempotency_key=idempotency_key)

    def read_object(self, object_type: str, external_id: str) -> Optional[Observation]:
        return self._inner.read_object(object_type, external_id)

    def search_objects(self, object_type: str, query: dict) -> List[Observation]:
        return self._inner.search_objects(object_type, query)

    def verify_action(self, object_type: str, external_id: str) -> Optional[Observation]:
        return self._inner.verify_action(object_type, external_id)

    def update_object(self, object_type: str, external_id: str, fields: dict, *, idempotency_key: str = "") -> ActionResult:
        return self._inner.update_object(object_type, external_id, fields, idempotency_key=idempotency_key)

    def execute_action(self, capability: str, inputs: dict, *, idempotency_key: str = "") -> ActionResult:
        return self._inner.execute_action(capability, inputs, idempotency_key=idempotency_key)

    def describe_capabilities(self) -> Tuple[str, ...]:
        return self._inner.describe_capabilities()

    def health(self) -> ProviderHealth:
        return self._inner.health()


class ApprovalGate:
    """What a live write-capable provider is given as its ``approval`` callback. It answers True only inside ``with gate.armed():``, which the
    Mission enters AFTER it has verified the person's approval against the proposal's content digest. Anywhere else it says no."""

    def __init__(self) -> None:
        self._on = False

    def __call__(self, *_a: Any, **_k: Any) -> bool:
        return self._on

    def armed(self) -> "ApprovalGate":
        return self

    def __enter__(self) -> "ApprovalGate":
        self._on = True
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._on = False

    @property
    def is_armed(self) -> bool:
        return self._on


# ── evidence containers ──────────────────────────────────────────────────────────────────────────────────
@dataclass
class HubSpotEvidence:
    deals: Tuple[Deal, ...] = ()
    contacts: Tuple[Contact, ...] = ()
    lines: Optional[Mapping[str, Tuple[Tuple[str, int], ...]]] = None     # deal id -> (line item id, amount); None = line ids not read
    notes: Tuple[str, ...] = ()
    tags: Tuple[Tagged, ...] = ()
    calls: int = 0


@dataclass
class StripeEvidence:
    charges: Tuple[Rec, ...] = ()
    refunds: Tuple[Rec, ...] = ()
    disputes: Tuple[Rec, ...] = ()
    customers: Tuple[Rec, ...] = ()
    line_sources: Mapping[str, str] = field(default_factory=dict)         # payout line id -> Stripe source id (ch_/re_/dp_)
    notes: Tuple[str, ...] = ()


# ── HubSpot ──────────────────────────────────────────────────────────────────────────────────────────────
class HubSpotFixtureSlot:
    name, mode = "hubspot", "fixture"

    def __init__(self, world: World) -> None:
        self._w = world

    def fetch(self, *, close_date_from: str, close_date_to: str) -> HubSpotEvidence:
        deals: List[Deal] = []
        lines: Dict[str, Tuple[Tuple[str, int], ...]] = {}
        for p in self._w.deals:
            obj = normalize("hubspot", {**p, "won_stage_ids": ()}, object_type="deal", provider_ref=p["id"])
            if obj is None or not (close_date_from <= obj.close_date <= close_date_to):
                continue
            deals.append(obj)
            lines[p["id"]] = tuple((li["id"], int(round(float(li["properties"]["amount"]) * 100))) for li in p.get("line_items", ()))
        contacts = tuple(c for c in (normalize("hubspot", c, object_type="contact", provider_ref=c["id"]) for c in self._w.contacts) if c is not None)
        return HubSpotEvidence(tuple(deals), contacts, lines, ("synthetic fixture: nothing was read from HubSpot",), (), 0)


class HubSpotLiveSlot:
    """Reads closed-won deals through the existing :class:`HubSpotDealSource` (read-only here: no write capability is ever invoked), after
    checking the portal. The deal's line item IDS are not part of the source's output, so ``lines`` is None and ``redevops:line`` tags are
    reported as unverified rather than trusted."""
    name, mode = "hubspot", "live"

    def __init__(self, source: Any, portal: Mapping[str, str]) -> None:
        self._src, self.portal = source, dict(portal)

    def fetch(self, *, close_date_from: str, close_date_to: str) -> HubSpotEvidence:
        b = self._src.fetch(close_date_from=close_date_from, close_date_to=close_date_to)
        return HubSpotEvidence(tuple(o for o in b.objects if isinstance(o, Deal)), tuple(o for o in b.objects if isinstance(o, Contact)), None,
                               tuple(b.notes), tuple(b.tags), b.calls)


def check_hubspot_portal(token: str, *, request: Optional[Callable] = None, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """GET /account-info/v3/details and refuse anything but the configured developer TEST portal (``REDEVOPS_HUBSPOT_ALLOWED_PORTAL``, no
    default; ``REDEVOPS_HUBSPOT_FORBIDDEN_PORTALS`` is refused outright). Returns {portal_id, account_type}. Never prints or returns the token;
    raises with the observed portal id (an id is not a secret) when it is not the allowed one. With the allowed portal unset it refuses before
    any call is made."""
    import os
    from .providers._wire import http_request
    cfg = os.environ if env is None else env
    allowed, forbidden = hubspot_allowed_portal(cfg), hubspot_forbidden_portals(cfg)
    status, body = (request or http_request)("GET", "https://api.hubapi.com/account-info/v3/details", {"Authorization": f"Bearer {token}"}, None)
    if status != 200 or not isinstance(body, Mapping):
        raise SlotConfigError(f"HubSpot portal check failed (http {status}): no data call was made")
    pid, kind = str(body.get("portalId", "")), str(body.get("accountType", ""))
    if pid in forbidden or pid != allowed or kind != HUBSPOT_ALLOWED_TYPE:
        raise SlotConfigError(f"refusing HubSpot portal {pid or '?'} ({kind or '?'}): only the configured portal ({HUBSPOT_ALLOWED_PORTAL_ENV}) of type {HUBSPOT_ALLOWED_TYPE} may be read; no data call was made")
    return {"portal_id": pid, "account_type": kind}


def build_hubspot_live(env: Mapping[str, str], gate: DataUseGate, *, customer_authorised: bool, request: Optional[Callable] = None,
                       adapter: Any = None) -> HubSpotLiveSlot:
    token = env.get("HUBSPOT_ACCESS_TOKEN") or env.get("HUBSPOT_SERVICE_KEY") or ""
    if not token:
        raise SlotConfigError("hubspot live needs " + " | ".join(LIVE_ENV["hubspot"][0]))
    portal = check_hubspot_portal(token, request=request, env=env)
    from ..integrations.business.deal_to_cash_run import DataUseContext, HubSpotDealSource
    if adapter is None:
        try:
            from ..integrations.live import EnvSecretResolver, live_registry
            registry = live_registry(("hubspot",), resolver=EnvSecretResolver(env={}, extra={"hubspot:token": {"access_token": token}}))
        except ImportError as e:
            raise SlotConfigError("hubspot live needs the connector plugin (pip install 'agentic-os[connectors]' at a release with the deal-to-cash surface)") from e
        adapter = registry.get("hubspot")
        if adapter is None:
            raise SlotConfigError("no HubSpot adapter in the installed connectors release")
    return HubSpotLiveSlot(HubSpotDealSource(adapter, DataUseContext(gate, customer_authorised=customer_authorised)), portal)


# ── Stripe ───────────────────────────────────────────────────────────────────────────────────────────────
class StripeFixtureSlot:
    name, mode = "stripe", "fixture"

    def __init__(self, world: World) -> None:
        self._w = world

    def evidence(self, payout_id: str) -> StripeEvidence:
        w = self._w
        mk = lambda kind, rid, md, **kw: Rec("stripe", kind, rid, parse_tags(md), **kw)            # noqa: E731
        charges = tuple(mk("charge", c["id"], c["metadata"], amount=c["amount"], currency=c["currency"], date=c["created"], customer=c["customer"])
                        for c in w.charges)
        refunds = tuple(mk("refund", r["id"], {}, amount=r["amount"], currency="usd", date=r["created"], parent=r["charge"]) for r in w.refunds)
        disputes = tuple(mk("dispute", d["id"], {}, amount=d["amount"], currency="usd", parent=d["charge"], status=d["status"]) for d in w.disputes)
        customers = tuple(mk("customer", c["id"], c["metadata"]) for c in w.customers)
        _, src = w.payout_txns()
        return StripeEvidence(charges, refunds, disputes, customers, src, ("synthetic fixture: nothing was read from Stripe",))

    def payout_provider(self, invoice_refs: Mapping[str, str]) -> IntegrationProvider:
        return self._w.stripe_payout_provider(invoice_refs)


class StripeChargeEvidenceReader:
    """GET-only reader for what the payout provider does not carry: a charge's metadata and customer, a refund's and a dispute's charge.
    Needs a Stripe key with read access to Charges, Refunds, Disputes and Customers (a wider restricted key than the payout one). Not run
    against Stripe. Capabilities ``billing.charge.read`` / ``billing.refund.read`` / ``billing.dispute.read`` / ``billing.customer.read`` are
    registered OPT_IN / NOT_VERIFIED (docs/connectors/xprovider-registry-requests.md); the gate still denies this reader, as it does the payout
    reader, until Stripe's metering and agent-registration dimensions are resolved in provider_data_use.yaml."""

    def __init__(self, api_key: str, *, request: Optional[Callable] = None, version: Optional[str] = None) -> None:
        from .providers import stripe_balance_core as core
        from .providers._wire import http_request
        if not api_key.startswith(("rk_", "sk_")):
            raise IntegrationError(IntegrationErrorCode.VALIDATION_FAILED, "not a Stripe API key")
        self._key, self._req, self._core = api_key, request or http_request, core
        self._version = core.STRIPE_API_VERSION if version is None else version

    def _get(self, path: str) -> Mapping[str, Any]:
        h = {"Authorization": f"Bearer {self._key}", **({"Stripe-Version": self._version} if self._version else {})}
        status, body = self._req("GET", f"{self._core.API_BASE}/{path}", h, None)
        if status != 200 or not isinstance(body, Mapping):
            raise IntegrationError(IntegrationErrorCode.OBJECT_NOT_FOUND if status == 404 else IntegrationErrorCode.PROVIDER_UNAVAILABLE,
                                   f"stripe read {path.split('/')[0]} (http {status})")
        return body

    @staticmethod
    def _day(epoch: Any) -> str:
        try:
            return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError, OSError):
            return ""

    def charge(self, cid: str) -> Rec:
        c = self._get(f"charges/{cid}")
        return Rec("stripe", "charge", str(c.get("id", cid)), parse_tags(c.get("metadata") or {}), amount=int(c.get("amount", 0)),
                   currency=str(c.get("currency", "")), date=self._day(c.get("created")), customer=str(c.get("customer") or ""))

    def refund(self, rid: str) -> Rec:
        r = self._get(f"refunds/{rid}")
        return Rec("stripe", "refund", str(r.get("id", rid)), parse_tags(r.get("metadata") or {}), amount=int(r.get("amount", 0)),
                   currency=str(r.get("currency", "")), date=self._day(r.get("created")), parent=str(r.get("charge") or ""))

    def dispute(self, did: str) -> Rec:
        d = self._get(f"disputes/{did}")
        return Rec("stripe", "dispute", str(d.get("id", did)), parse_tags(d.get("metadata") or {}), amount=int(d.get("amount", 0)),
                   currency=str(d.get("currency", "")), parent=str(d.get("charge") or ""), status=str(d.get("status", "")))

    def customer(self, cid: str) -> Rec:
        c = self._get(f"customers/{cid}")
        return Rec("stripe", "customer", str(c.get("id", cid)), parse_tags(c.get("metadata") or {}))


class StripeLiveSlot:
    name, mode = "stripe", "live"

    def __init__(self, env: Mapping[str, str], gate: DataUseGate, *, customer_authorised: bool, request: Optional[Callable] = None) -> None:
        from .providers.stripe_payouts import StripePayoutsProvider
        key = env.get("STRIPE_API_KEY", "")
        kw = {"request": request} if request is not None else {}
        self._env, self._gate, self._auth, self._kw, self._key = env, gate, customer_authorised, kw, key
        self._payouts = GatedProvider(StripePayoutsProvider(key, api_version=env.get("STRIPE_API_VERSION") or None, **kw), gate,
                                      registry_name="stripe", caps=_STRIPE_CAPS, customer_authorised=customer_authorised)
        self._reader = StripeChargeEvidenceReader(key, **kw)
        self.gated = [self._payouts]

    def _require_reader(self, cap: str) -> None:
        d = self._gate.check_invoke("stripe", cap, conditions=gate_conditions(customer_authorised=self._auth), point=f"deal-to-cash-xprov:{cap}")
        self._payouts.decisions.append((cap, d.allowed, d.code))
        self._gate.require(d)

    def evidence(self, payout_id: str) -> StripeEvidence:
        lines = self._payouts.search_objects("balance_transaction", {"payout": payout_id})
        src = {o.external_id: str(o.normalized_fields.get("source", "")) for o in lines}
        charges: Dict[str, Rec] = {}
        refunds: List[Rec] = []
        disputes: List[Rec] = []
        for sid in sorted({s for s in src.values() if s}):
            if sid.startswith(("ch_", "py_")):
                self._require_reader("billing.charge.read")
                charges[sid] = self._reader.charge(sid)
            elif sid.startswith("re_"):
                self._require_reader("billing.refund.read")
                refunds.append(self._reader.refund(sid))
            elif sid.startswith(("du_", "dp_")):
                self._require_reader("billing.dispute.read")
                disputes.append(self._reader.dispute(sid))
        for r in refunds + disputes:                       # the charge a refund/dispute belongs to may sit in an earlier payout
            if r.parent and r.parent not in charges:
                self._require_reader("billing.charge.read")
                charges[r.parent] = self._reader.charge(r.parent)
        customers = []
        for cid in sorted({c.customer for c in charges.values() if c.customer}):
            self._require_reader("billing.customer.read")
            customers.append(self._reader.customer(cid))
        return StripeEvidence(tuple(charges.values()), tuple(refunds), tuple(disputes), tuple(customers), src, ())

    def payout_provider(self, invoice_refs: Mapping[str, str]) -> IntegrationProvider:
        from .providers.stripe_payouts import StripePayoutsProvider
        return GatedProvider(StripePayoutsProvider(self._key, api_version=self._env.get("STRIPE_API_VERSION") or None, invoice_refs=invoice_refs,
                                                   **self._kw), self._gate, registry_name="stripe", caps=_STRIPE_CAPS, customer_authorised=self._auth)


# ── accounting ───────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class AccountingSlot:
    name: str                                            # parity-harness name: erpnext | quickbooks | xero | business-central | reference-ledger
    mode: str                                            # fixture | live
    provider: IntegrationProvider
    register: Optional[Callable[[], List[Tuple[str, str]]]] = None   # (DocNumber, memo); None = the backend cannot list invoice memos
    handle: Any = None                                   # fixture: the parity BackendUnderTest (store views for assertions)
    approval: Optional[ApprovalGate] = None              # live: the callback the real provider's write is gated by
    gated: Optional[GatedProvider] = None

    @property
    def registry_name(self) -> str:
        return self.name.replace("-", "_")

    def close(self) -> None:
        if self.handle is not None:
            self.handle.close()


def build_accounting_fixture(name: str, world: World) -> AccountingSlot:
    harnesses, skipped = ac.load_backends()
    if name not in harnesses:
        raise SlotConfigError(f"accounting backend {name!r} is not available: {skipped.get(name, 'unknown backend')}")
    b = harnesses[name].make()
    b.seed(world.accounting_scenario())
    return AccountingSlot(name, "fixture", CountingProvider(b.accounting), register=world.register, handle=b)


def build_accounting_live(name: str, env: Mapping[str, str], gate: DataUseGate, *, customer_authorised: bool,
                          request: Optional[Callable] = None) -> AccountingSlot:
    if name not in LIVE_ENV:
        raise SlotConfigError(f"accounting backend {name!r} has no live path")
    missing = missing_credentials(name, env)
    if missing:
        raise SlotConfigError(f"{name} live needs: " + "; ".join(missing))
    approval = ApprovalGate()
    kw: Dict[str, Any] = {"env": dict(env), "approval": approval}
    if request is not None:
        kw["request"] = request
    try:
        if name == "quickbooks":
            from .providers.quickbooks import QuickBooksIntegrationProvider
            inner = QuickBooksIntegrationProvider.from_env(**kw)
        elif name == "xero":
            from .providers.xero import XeroIntegrationProvider
            inner = XeroIntegrationProvider.from_env(**kw)
        elif name == "business-central":
            from .providers.business_central import BusinessCentralIntegrationProvider
            inner = BusinessCentralIntegrationProvider.from_env(**kw)
        else:                                            # erpnext
            from .providers.erpnext_accounting import ErpnextAccountingProvider, PayoutAccounts
            import importlib
            bop = importlib.import_module("books.operator")                 # ImportError -> SlotConfigError below
            op = bop.build_books_operator()
            poster = lambda body: op.invoke("books.post_payment_entry", {**body, "_approval": {"approved": approval.is_armed}})   # noqa: E731
            inner = ErpnextAccountingProvider(env["ERPNEXT_URL"].rstrip("/"), token=f"{env['ERPNEXT_API_KEY']}:{env['ERPNEXT_API_SECRET']}",
                                              accounts=PayoutAccounts.from_json(env["BOOKS_PAYOUT_ACCOUNTS"]), poster=poster)
    except ImportError as e:
        raise SlotConfigError(f"{name} live is not importable in this environment: {e}") from e
    gp = GatedProvider(inner, gate, registry_name=name.replace("-", "_"), caps=_ACCOUNTING_CAPS, customer_authorised=customer_authorised,
                       armed=lambda: approval.is_armed)
    return AccountingSlot(name, "live", CountingProvider(gp), register=None, approval=approval, gated=gp)


# ── the three slots together ─────────────────────────────────────────────────────────────────────────────
@dataclass
class Slots:
    hubspot: Any
    stripe: Any
    accounting: AccountingSlot
    gate: DataUseGate
    world: Optional[World] = None
    customer_authorised: bool = False

    def modes(self) -> Dict[str, str]:
        return {"hubspot": self.hubspot.mode, "stripe": self.stripe.mode, "accounting": self.accounting.mode}

    def status(self) -> List[dict]:
        """One row per slot: its mode and what that mode rests on. A fixture row says so in so many words."""
        out = []
        for slot, prov in (("hubspot", "hubspot"), ("stripe", "stripe"), ("accounting", self.accounting.name)):
            mode = self.modes()[slot]
            live_level, basis = SLOT_LEVELS[prov]
            out.append({"slot": slot, "provider": prov, "mode": mode,
                        "level": FIXTURE if mode == "fixture" else live_level,
                        "basis": "synthetic fixture: not evidence of live behaviour" if mode == "fixture" else basis,
                        "live_capable_level": live_level})
        return out

    def close(self) -> None:
        self.accounting.close()


def resolve_modes(mode: str, backend: str, env: Mapping[str, str], overrides: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """``fixture`` | ``live`` | ``auto`` (a slot is live when its credentials are in the environment). ``overrides`` sets single slots."""
    if mode not in ("fixture", "live", "auto"):
        raise SlotConfigError(f"mode must be fixture|live|auto, got {mode!r}")
    base = {"hubspot": "hubspot", "stripe": "stripe", "accounting": backend}
    out = {}
    for slot, prov in base.items():
        out[slot] = {"fixture": "fixture", "live": "live"}.get(mode) or ("live" if credentials_present(prov, env) else "fixture")
    out.update({k: v for k, v in (overrides or {}).items() if k in out})
    return out


def build_slots(*, mode: str = "fixture", backend: str = "reference-ledger", world: Optional[World] = None, env: Optional[Mapping[str, str]] = None,
                gate: Optional[DataUseGate] = None, overrides: Optional[Mapping[str, str]] = None, customer_authorised: bool = False,
                request: Optional[Callable] = None) -> Slots:
    """The one place a fixture provider is swapped for a live one. ``live`` never falls back to a fixture: a missing credential is an error that
    names the variables. ``auto`` is the only mode that mixes, and ``Slots.status()`` says which slot is which."""
    e = dict(os.environ if env is None else env)
    modes = resolve_modes(mode, backend, e, overrides)
    gate = gate or DataUseGate()
    if "fixture" in modes.values() and world is None:
        raise SlotConfigError("a fixture slot needs a World (xprov_world.scenario(...))")
    problems = [f"{slot} ({prov}) live needs: " + "; ".join(missing_credentials(prov, e) or ("a live path (none exists)",))
                for slot, prov in (("hubspot", "hubspot"), ("stripe", "stripe"), ("accounting", backend))
                if modes[slot] == "live" and not credentials_present(prov, e)]
    if problems:                                                            # live never falls back to a fixture
        raise SlotConfigError(" / ".join(problems))
    hub = build_hubspot_live(e, gate, customer_authorised=customer_authorised, request=request) if modes["hubspot"] == "live" else HubSpotFixtureSlot(world)
    stripe = StripeLiveSlot(e, gate, customer_authorised=customer_authorised, request=request) if modes["stripe"] == "live" else StripeFixtureSlot(world)
    acct = (build_accounting_live(backend, e, gate, customer_authorised=customer_authorised, request=request)
            if modes["accounting"] == "live" else build_accounting_fixture(backend, world))
    return Slots(hub, stripe, acct, gate, world, customer_authorised)


def data_use_preview(slots: Slots, *, customer_authorised: bool = False) -> List[dict]:
    """What the gate WOULD say about a live call to each capability this workflow uses, today. Fixture runs show it so a green fixture result
    is never mistaken for 'a live run would be allowed'."""
    rows = []
    wanted = [("hubspot", "rest", ["crm.pipeline.read", "crm.deal.search", "crm.deal.read", "crm.contact.read", "crm.company.read"]),
              ("stripe", "direct", ["billing.payout.read", "billing.balance_transaction.list", "billing.charge.read", "billing.refund.read",
                                    "billing.dispute.read", "billing.customer.read"]),
              (slots.accounting.registry_name, "direct", ["billing.invoice.read", "billing.payment.read", "accounting.ledger.read",
                                                           "accounting.journal.create"])]
    for prov, channel, caps in wanted:
        for cap in caps:
            d = slots.gate.check_invoke(prov, cap, channel=channel, conditions=gate_conditions(customer_authorised=customer_authorised, human_approved=cap.endswith(".create")),
                                        point="deal-to-cash-xprov:preview")
            rows.append({"provider": prov, "capability": cap, "allowed": d.allowed, "code": d.code})
    return rows
