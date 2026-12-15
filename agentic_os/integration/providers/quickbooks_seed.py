"""Seed a QuickBooks Online SANDBOX company with the books the stripe-sandbox actual demo needs. LIVE-READY, offline-verified only.

Nothing here has been run against Intuit. It is written from the public Accounting API documentation and exercised against
:class:`.quickbooks_fake.FakeQuickBooks` (a synthetic stand-in); the first real run will tell whether the company accepts the
account types and the tag conventions below. It runs against a real company only when the owner later supplies sandbox credentials.

What it creates (the layout the QuickBooks provider and the runbook already assume, :mod:`.quickbooks`):

  * the six account ROLES the clearing entry maps to, six DIFFERENT accounts: bank, processor clearing, processor fees (expense),
    refund settlement (the company's Accounts Receivable account, which is what a credit memo sits on), dispute hold (Other Current
    Asset) and adjustment suspense (Other Current Liability). It prints the ``QUICKBOOKS_ACCOUNT_*`` values the provider reads.
  * one customer and one invoice per DocNumber ``SYN-INV-A`` 4,200.00, ``SYN-INV-B`` 3,550.00, ``SYN-INV-C`` 2,250.00, and the four
    customer receipts that pay them (invoice C is paid by TWO receipts, 2,070.00 + 180.00, which is how Stripe sees it).
  * a credit memo ``SYN-CN-B`` for the 250.00 refund of invoice B, tagged ``redevops:credit-for=SYN-INV-B;`` in its PrivateNote.
  * SEPARATELY (``deposit``): the payout bank deposit tagged ``redevops:payout=<po_...>;``. The ``po_`` id is a REQUIRED argument so the
    deposit can only be created after the payout exists and has been checked (``seed_payout_scenario.py status``). Until then 9,263.80
    is the EXPECTED payout, not a deposit, and this tool will not book it.

Safety: SANDBOX ONLY (``QUICKBOOKS_ENVIRONMENT`` must be ``sandbox``; ``production`` is refused, anything else too). DRY-RUN by default:
without ``--apply`` it only reads (GET) and reports what it would create. Idempotent: every object is looked up by its name or
DocNumber first, written with a deterministic ``requestid``, and an existing object with a different amount is reported as a
MISMATCH and never overwritten; a re-run creates nothing. Credentials come from ``QUICKBOOKS_*`` in the environment (``INTUIT_CLIENT_ID`` / ``INTUIT_CLIENT_SECRET`` are accepted as aliases for the client pair) and are never
printed (the provider's token manager scrubs them).

KNOWN CAVEAT (needs the owner / an accountant): the contract's clearing entry debits the bank account with the net payout, and the
seeded Deposit also lands in the bank account. Booking both double-counts the bank in a real ledger; in a throwaway sandbox it is
visible and harmless, but the convention has to be settled before any real company (see docs/STRIPE_QUICKBOOKS_INTEGRATION.md).

    python -m agentic_os.integration.providers.quickbooks_seed plan
    python -m agentic_os.integration.providers.quickbooks_seed books [--apply]
    python -m agentic_os.integration.providers.quickbooks_seed deposit --payout-id po_... [--payout-amount 9263.80] [--apply]
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import os
import re
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .. import accounting_contract as ac
from .. import stripe_sandbox_actual as sbx
from . import quickbooks_core as core
from ._wire import http_request
from .quickbooks import _post_form

CREDIT_TAG = "redevops:credit-for="
PAYOUT_TAG = "redevops:payout="
ITEM_NAME = "Redevops demo service"
CUSTOMER_NAME = "Demo Customer (redevops sandbox)"
_PO = re.compile(r"^po_[A-Za-z0-9]{3,80}$")
_KEYS = {"account": "Account", "customer": "Customer", "item": "Item", "invoice": "Invoice", "payment": "Payment",
         "creditmemo": "CreditMemo", "deposit": "Deposit"}

#: role -> (env variable the provider reads, account name we create, QBO AccountType, adopt rule). ``adopt``: ``"only"`` = the company's one
#: existing account of that type IS the role (the Accounts Receivable account a credit memo sits on); ``"name"`` = an existing account of
#: that type whose name names the role (``ROLE_KEYWORDS``) is adopted when exactly one matches; otherwise ours is created. Anything ambiguous is refused.
ROLE_ACCOUNTS: Tuple[Tuple[str, str, str, str, str], ...] = (
    ("bank", "QUICKBOOKS_ACCOUNT_BANK", "Stripe Payout Bank (demo)", "Bank", "name"),
    ("clearing", "QUICKBOOKS_ACCOUNT_CLEARING", "Stripe Clearing (demo)", "Other Current Asset", "name"),
    ("fees", "QUICKBOOKS_ACCOUNT_FEES", "Stripe Fees (demo)", "Expense", "name"),
    ("refund settlement", "QUICKBOOKS_ACCOUNT_REFUNDS", "Accounts Receivable (A/R)", "Accounts Receivable", "only"),
    ("dispute hold", "QUICKBOOKS_ACCOUNT_DISPUTE_HOLD", "Stripe Dispute Hold (demo)", "Other Current Asset", "name"),
    ("adjustment suspense", "QUICKBOOKS_ACCOUNT_ADJUSTMENT", "Stripe Adjustment Suspense (demo)", "Other Current Liability", "name"),
)
ROLE_KEYWORDS = {"bank": ("stripe", ("bank", "payout")), "clearing": ("stripe", ("clearing",)), "fees": ("stripe", ("fee",)),
                 "dispute hold": ("stripe", ("dispute",)), "adjustment suspense": ("stripe", ("adjust", "suspense"))}
ACCOUNT_ENV = {role: env for role, env, *_ in ROLE_ACCOUNTS}


def _q(v: str) -> str:
    return v.replace("\\", "\\\\").replace("'", "\\'")


class SeedRefused(Exception):
    """The tool refuses to run (production, a bad id, an object that disagrees with the scenario). Nothing was written for it."""


@dataclass
class Outcome:
    kind: str
    key: str
    status: str                  # exists | would-create | created | MISMATCH
    qbo_id: str = ""
    detail: str = ""


@dataclass
class Report:
    apply: bool
    outcomes: List[Outcome] = field(default_factory=list)
    env_lines: Dict[str, str] = field(default_factory=dict)

    def add(self, o: Outcome) -> Outcome:
        self.outcomes.append(o)
        return o

    @property
    def created(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "created")

    @property
    def mismatches(self) -> List[Outcome]:
        return [o for o in self.outcomes if o.status == "MISMATCH"]


class SeedClient(core.QuickBooksClient):
    """The provider's QuickBooks client plus creates of the entities the seeding needs (the shared core only posts journal entries)."""

    def company_info(self) -> Dict[str, Any]:
        """CompanyInfo of the connected company, read on the SANDBOX host only (``check_environment`` already refused anything else)."""
        data = self._call("GET", f"companyinfo/{self.realm_id}", {}, None, retry_safe=True)
        info = data.get("CompanyInfo")
        if not isinstance(info, Mapping):
            raise core.QboError("schema_changed", "no CompanyInfo in the answer")
        return dict(info)

    def find_item(self, name: str) -> Optional[Dict[str, Any]]:
        """Item is not on the shared core's read whitelist (the provider never reads items), so the seeding tool issues this one
        fixed-shape query itself; the name is escaped, nothing else is interpolated."""
        q = f"select * from Item where Name = '{_q(name)}' startposition 1 maxresults 2"
        data = self._call("GET", "query", {"query": q}, None, retry_safe=True)
        rows = (data.get("QueryResponse") or {}).get("Item", [])
        if len(rows) > 1:
            raise SeedRefused(f"item {name!r} is ambiguous in this company: refusing to guess")
        return dict(rows[0]) if rows else None

    def create_entity(self, resource: str, payload: Mapping[str, Any], *, request_id: str) -> Dict[str, Any]:
        if resource not in _KEYS:
            raise core.QboError("validation_failed", f"the seeding tool does not create {resource!r}")
        if not request_id or len(request_id) > 50 or not re.match(r"^[A-Za-z0-9_.-]+$", request_id):
            raise core.QboError("validation_failed", "requestid is required (<= 50 chars, [A-Za-z0-9_.-])")
        data = self._call("POST", resource, {"requestid": request_id}, core.dumps_exact(payload), retry_safe=True)
        obj = data.get(_KEYS[resource])
        if not isinstance(obj, Mapping):
            raise core.QboError("schema_changed", f"no {_KEYS[resource]} object in the answer")
        return dict(obj)


#: Accepted aliases: the owner's Vault entry (vibexgen/intuit-test) names the pair INTUIT_CLIENT_ID / INTUIT_CLIENT_SECRET. The
#: QUICKBOOKS_* name wins when both are set; nothing is renamed in the secret store, the mapping happens here, at run time.
ENV_ALIASES = {"QUICKBOOKS_CLIENT_ID": "INTUIT_CLIENT_ID", "QUICKBOOKS_CLIENT_SECRET": "INTUIT_CLIENT_SECRET"}


def with_env_aliases(env: Mapping[str, str]) -> Dict[str, str]:
    """A copy of ``env`` in which each missing ``QUICKBOOKS_CLIENT_*`` is filled from its ``INTUIT_CLIENT_*`` alias."""
    out = dict(env)
    for primary, alias in ENV_ALIASES.items():
        if not out.get(primary) and out.get(alias):
            out[primary] = out[alias]
    return out


@dataclass
class AccountPlan:
    role: str
    env: str
    name: str            # the name we create it under
    type: str
    action: str          # exists | create
    qbo_id: str = ""
    adopted_name: str = ""     # set when an existing account under another name is the role


def plan_accounts(client: Any) -> List[AccountPlan]:
    """Read the company's chart (GET only) and decide, per role, between an existing account and a new one. Deterministic and
    refuses (``SeedRefused``) rather than guesses: an account exactly named as ours wins; the Accounts Receivable role takes the
    company's one A/R account; any other role adopts an existing account only when exactly one of the right type carries the
    role's words in its name. Used by ``books`` and by the connect step, so a customer gets the same behaviour."""
    chart = client.query("Account", all_pages=True)
    out: List[AccountPlan] = []
    taken: set = set()
    for role, env, name, typ, adopt in ROLE_ACCOUNTS:
        same_type = [a for a in chart if a.get("AccountType") == typ]
        ours = [a for a in same_type if a.get("Name") == name]
        pick = None
        if len(ours) > 1:
            raise SeedRefused(f"account {name!r} exists more than once: refusing to guess")
        if ours:
            pick = ours[0]
        elif adopt == "only":
            if len(same_type) > 1:
                named = [a for a in same_type if a.get("Name") == name]
                if len(named) != 1:
                    raise SeedRefused(f"the company has {len(same_type)} {typ} accounts: name the one that settles credit memos")
            pick = same_type[0] if same_type else None
        elif adopt == "name":
            must, any_of = ROLE_KEYWORDS[role]
            cand = [a for a in same_type if must in str(a.get("Name", "")).lower()
                    and any(k in str(a.get("Name", "")).lower() for k in any_of) and str(a["Id"]) not in taken]
            if len(cand) > 1:
                raise SeedRefused(f"{len(cand)} existing {typ} accounts could be the {role} account: refusing to guess")
            pick = cand[0] if cand else None
        if pick is not None:
            taken.add(str(pick["Id"]))
            out.append(AccountPlan(role, env, name, typ, "exists", str(pick["Id"]),
                                   "" if pick.get("Name") == name else str(pick.get("Name", ""))))
        else:
            out.append(AccountPlan(role, env, name, typ, "create"))
    return out


#: Non-secret connection record written by the connect step and read by the demo and the seeding tool, so nobody looks ids up.
def config_path(env: Mapping[str, str]) -> str:
    return env.get("QUICKBOOKS_CONFIG_PATH") or os.path.join(os.path.expanduser("~"), ".config", "redevops", "quickbooks-sandbox-config.json")


def token_path(env: Mapping[str, str]) -> str:
    return env.get("QUICKBOOKS_TOKEN_STORE_PATH") or os.path.join(os.path.expanduser("~"), ".config", "redevops", "quickbooks-sandbox-token.json")


CONFIG_STORE_KEYS = ("token_store", "vault_addr", "vault_path")     # non-secret: which store, the Vault address (a tunnel), MOUNT/PATH


def write_connection_config(path: str, *, realm_id: str, company: str, accounts: Mapping[str, str], created: List[str],
                            token_store_path: str = "") -> None:
    import json
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    rec = {"environment": "sandbox", "realm_id": realm_id, "company": company, "accounts": dict(accounts), "created_accounts": created,
           "token_store_path": token_store_path,
           "note": "non-secret: ids and where the token lives only. The refresh token itself is in Vault (or the owner-only file), never here."}
    try:                                                       # a reconnect must not drop the owner's token-store choice
        with open(path, "r", encoding="utf-8") as fh:
            prev = json.load(fh)
        rec.update({k: prev[k] for k in CONFIG_STORE_KEYS if prev.get(k)})
    except (OSError, ValueError):
        pass
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(rec, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def with_connection_config(env: Mapping[str, str]) -> Dict[str, str]:
    """``env`` plus what the connect step recorded (realm id, the six ``QUICKBOOKS_ACCOUNT_*`` ids, the token-file path), for every name the
    caller has not already set. A missing file changes nothing."""
    import json
    out = dict(env)
    try:
        with open(config_path(env), "r", encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return out
    if rec.get("environment") != "sandbox":
        return out
    out.setdefault("QUICKBOOKS_REALM_ID", str(rec.get("realm_id", "")))
    for k, v in (rec.get("accounts") or {}).items():
        out.setdefault(k, str(v))
    tp = str(rec.get("token_store_path") or token_path(env))
    if os.path.exists(tp):
        out.setdefault("QUICKBOOKS_TOKEN_STORE_PATH", tp)
    for key, name in (("token_store", "QUICKBOOKS_TOKEN_STORE"), ("vault_addr", "VAULT_ADDR"), ("vault_path", "QUICKBOOKS_VAULT_PATH")):
        if rec.get(key):                                       # the Vault choice lives in this non-secret file; the environment still wins
            out.setdefault(name, str(rec[key]))
    return out



def check_environment(env: Mapping[str, str]) -> str:
    environment = env.get("QUICKBOOKS_ENVIRONMENT", "sandbox") or "sandbox"
    if environment != "sandbox":
        raise SeedRefused(f"QUICKBOOKS_ENVIRONMENT is {environment!r}: this tool seeds a SANDBOX company only and never touches production")
    return environment


def build_client(env: Mapping[str, str], *, request: Callable = http_request, store: Optional[core.TokenStore] = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time) -> SeedClient:
    env = with_connection_config(with_env_aliases(env))
    environment = check_environment(env)
    try:
        realm = core.check_realm(env.get("QUICKBOOKS_REALM_ID", ""))
        client_id, secret = env.get("QUICKBOOKS_CLIENT_ID", ""), env.get("QUICKBOOKS_CLIENT_SECRET", "")
        if not client_id or not secret:
            raise core.QboError("auth_revoked", "set QUICKBOOKS_CLIENT_ID and QUICKBOOKS_CLIENT_SECRET")
    except core.QboError as e:
        raise SeedRefused(e.detail or e.code) from None
    if store is None:
        default = os.path.join(os.path.expanduser("~"), ".config", "redevops", f"quickbooks-{environment}-{realm}.json")
        from .quickbooks_token_coord import store_from_env
        store = store_from_env(env, default)
    from .quickbooks_token_coord import build_token_manager
    tokens = build_token_manager(
        recovery_path=token_path(env) + ".pending",
        client_id=client_id, client_secret=lambda: secret, store=store, post_form=_post_form(request),
        bootstrap_refresh_token=lambda: env.get("QUICKBOOKS_REFRESH_TOKEN", ""), clock=clock)
    return SeedClient(tokens=tokens, request=request, realm_id=realm, environment=environment, sleep=sleep)


# ── what the seeding creates, as plain data (also printed by ``plan``, offline) ─────────────────────────
def planned_objects(*, base_date: str = "2026-12-01") -> Dict[str, List[dict]]:
    """The books for the scenario: accounts, customers, invoices, payments, the credit memo. Amounts are minor units."""
    d0 = datetime.date.fromisoformat(base_date)
    day = lambda n: (d0 + datetime.timedelta(days=n)).isoformat()      # noqa: E731
    cust = CUSTOMER_NAME
    customers = [{"name": cust, "ref": "all"}]
    invoices = [{"doc": ref, "amount": amt, "customer": cust, "date": day(i), "due": day(i + 10)}
                for i, (ref, amt) in enumerate(sbx.INVOICES)]
    payments = [{"ref": f"RDO-PAY-{sid}", "invoice": inv, "amount": gross, "date": day(5), "customer": cust}
                for sid, inv, gross, _fee in sbx.PAYMENTS]
    credit = [{"doc": sbx.CREDIT_NOTE_REF, "invoice": sbx.REFUND[1], "amount": sbx.REFUND[2], "date": day(9),
               "customer": cust, "note": f"{CREDIT_TAG}{sbx.REFUND[1]};"}]
    accounts = [{"role": role, "env": env, "name": name, "type": typ, "adopt": bool(adopt == "only")}
                for role, env, name, typ, adopt in ROLE_ACCOUNTS]
    return {"accounts": accounts, "customers": customers, "invoices": invoices, "payments": payments, "credit_memos": credit}


class Seeder:
    def __init__(self, client: SeedClient, *, apply: bool, out: Callable[[str], None] = print):
        self.c, self.apply, self.out = client, apply, out
        self.report = Report(apply=apply)
        self.ids: Dict[str, str] = {}          # name/DocNumber -> QBO Id (a placeholder in a dry run when it does not exist yet)

    # -- one object: find it, else create it (apply) or say it would be created (dry run) --------------------
    def _ensure(self, kind: str, key: str, found: Optional[Mapping[str, Any]], payload: Mapping[str, Any], *,
                resource: str, check: Optional[Callable[[Mapping[str, Any]], str]] = None) -> Outcome:
        if found is not None:
            problem = check(found) if check else ""
            self.ids[key] = str(found["Id"])
            return self.report.add(Outcome(kind, key, "MISMATCH" if problem else "exists", str(found["Id"]), problem))
        if not self.apply:
            self.ids.setdefault(key, f"<{key}>")
            return self.report.add(Outcome(kind, key, "would-create"))
        made = self.c.create_entity(resource, payload, request_id=f"rd-seed-{resource}-{_slug(key)}")
        self.ids[key] = str(made["Id"])
        return self.report.add(Outcome(kind, key, "created", str(made["Id"])))

    def _one(self, entity: str, where: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        rows = self.c.query(entity, where, max_results=2)
        if len(rows) > 1:
            raise SeedRefused(f"{entity} {dict(where)} is ambiguous in this company: refusing to guess")
        return rows[0] if rows else None

    # -- the books --------------------------------------------------------------------------------------------
    def accounts(self) -> None:
        for ap in plan_accounts(self.c):
            found = {"Id": ap.qbo_id, "AccountType": ap.type} if ap.action == "exists" else None
            o = self._ensure("account", ap.name, found, {"Name": ap.name, "AccountType": ap.type}, resource="account")
            if ap.adopted_name and o.status == "exists":
                o.detail = f"adopts existing account {ap.adopted_name!r}"
            if o.qbo_id or o.status == "would-create":
                self.report.env_lines[ap.env] = self.ids[ap.name]
            self.out(_fmt(o, f"{ap.role:<20}"))

    def _first(self, entity: str, where: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        rows = self.c.query(entity, where, max_results=1)
        return rows[0] if rows else None

    def customers(self) -> None:
        for cu in planned_objects()["customers"]:
            found = self._one("Customer", {"DisplayName": cu["name"]})
            o = self._ensure("customer", cu["name"], found, {"DisplayName": cu["name"]}, resource="customer")
            self.out(_fmt(o))

    def item(self) -> None:
        income = self._first("Account", {"AccountType": "Income"})
        found = self.c.find_item(ITEM_NAME)
        if found is None and income is None:
            raise SeedRefused("this company has no Income account to attach the demo service item to")
        payload = {"Name": ITEM_NAME, "Type": "Service", "IncomeAccountRef": {"value": str(income["Id"]) if income else "0"}}
        self.out(_fmt(self._ensure("item", ITEM_NAME, found, payload, resource="item")))

    @staticmethod
    def _sales_line(amount: int, item_id: str) -> dict:
        return {"DetailType": "SalesItemLineDetail", "Amount": core.minor_to_dec(amount),
                "SalesItemLineDetail": {"ItemRef": {"value": item_id}}}

    def invoices(self) -> None:
        for inv in planned_objects()["invoices"]:
            found = self._one("Invoice", {"DocNumber": inv["doc"]})
            want = core.minor_to_dec(inv["amount"])
            payload = {"DocNumber": inv["doc"], "TxnDate": inv["date"], "DueDate": inv["due"],
                       "CustomerRef": {"value": self.ids[inv["customer"]]}, "Line": [self._sales_line(inv["amount"], self.ids[ITEM_NAME])]}
            o = self._ensure("invoice", inv["doc"], found, payload, resource="invoice",
                             check=lambda f, w=want: "" if core.to_decimal(f.get("TotalAmt")) == w else
                             f"invoice exists with total {f.get('TotalAmt')}, scenario says {w}")
            self.out(_fmt(o))

    def payments(self) -> None:
        for p in planned_objects()["payments"]:
            cust = self.ids[p["customer"]]
            found = None
            if not cust.startswith("<"):
                for row in self.c.query("Payment", {"CustomerRef": cust}, all_pages=True):
                    if row.get("PaymentRefNum") == p["ref"]:
                        found = row
                        break
            amt = core.minor_to_dec(p["amount"])
            inv_id = self.ids[p["invoice"]]
            payload = {"PaymentRefNum": p["ref"], "TxnDate": p["date"], "CustomerRef": {"value": cust}, "TotalAmt": amt,
                       "DepositToAccountRef": {"value": self.ids["Stripe Clearing (demo)"]},
                       "Line": [{"Amount": amt, "LinkedTxn": [{"TxnId": inv_id, "TxnType": "Invoice"}]}]}
            o = self._ensure("payment", p["ref"], found, payload, resource="payment",
                             check=lambda f, w=amt: "" if core.to_decimal(f.get("TotalAmt")) == w else
                             f"payment exists with total {f.get('TotalAmt')}, scenario says {w}")
            self.out(_fmt(o))

    def credit_memos(self) -> None:
        for cm in planned_objects()["credit_memos"]:
            found = self._one("CreditMemo", {"DocNumber": cm["doc"]})
            want = core.minor_to_dec(cm["amount"])
            payload = {"DocNumber": cm["doc"], "TxnDate": cm["date"], "CustomerRef": {"value": self.ids[cm["customer"]]},
                       "PrivateNote": cm["note"], "Line": [self._sales_line(cm["amount"], self.ids[ITEM_NAME])]}

            def check(f: Mapping[str, Any], w: Decimal = want, note: str = cm["note"]) -> str:
                if core.to_decimal(f.get("TotalAmt")) != w:
                    return f"credit memo exists with total {f.get('TotalAmt')}, scenario says {w}"
                return "" if note in core.clean_text(f.get("PrivateNote"), 4000) else "credit memo exists without the redevops:credit-for tag"
            self.out(_fmt(self._ensure("credit memo", cm["doc"], found, payload, resource="creditmemo", check=check)))

    def books(self) -> Report:
        for step in (self.accounts, self.customers, self.item, self.invoices, self.payments, self.credit_memos):
            step()
        return self.report

    # -- the payout deposit (only after the payout is verified) ---------------------------------------------------
    def deposit(self, payout_id: str, amount: int, date: str) -> Report:
        bank = self._one("Account", {"Name": "Stripe Payout Bank (demo)"})
        clearing = self._one("Account", {"Name": "Stripe Clearing (demo)"})
        if bank is None or clearing is None:
            raise SeedRefused("the demo bank and clearing accounts do not exist in this company: run `books --apply` first")
        tag = f"{PAYOUT_TAG}{payout_id};"
        found = None
        since = (datetime.date.fromisoformat(date) - datetime.timedelta(days=400)).isoformat()
        for d in self.c.query("Deposit", {"TxnDate": (">=", since)}, all_pages=True):
            if tag in core.clean_text(d.get("PrivateNote"), 4000):
                found = d
                break
        want = core.minor_to_dec(amount)
        payload = {"TxnDate": date, "PrivateNote": tag, "DepositToAccountRef": {"value": str(bank["Id"])},
                   "Line": [{"Amount": want, "DetailType": "DepositLineDetail",
                             "DepositLineDetail": {"AccountRef": {"value": str(clearing["Id"])}}}]}
        o = self._ensure("deposit", payout_id, found, payload, resource="deposit",
                         check=lambda f: "" if core.to_decimal(f.get("TotalAmt")) == want else
                         f"a deposit for {payout_id} exists with total {f.get('TotalAmt')}, expected {want}")
        self.out(_fmt(o))
        return self.report


def _slug(key: str) -> str:
    """Deterministic and short enough for QBO's 50-character requestid (``rd-seed-<resource>-<slug>``)."""
    return re.sub(r"[^A-Za-z0-9]+", "-", key).strip("-")[:20] + "-" + hashlib.sha256(key.encode()).hexdigest()[:6]


def _fmt(o: Outcome, prefix: str = "") -> str:
    return f"  {o.kind:<12}{prefix} {o.key:<44} {o.status}" + (f" (id {o.qbo_id})" if o.qbo_id and o.status != "exists" else "") + \
        (f"  {o.detail}" if o.detail else "")


def check_payout_id(payout_id: str) -> str:
    if "SYNTH" in (payout_id or "").upper():
        raise SeedRefused("that is the synthetic fixture payout id, not a real payout: no deposit is booked for it")
    if not _PO.match(payout_id or ""):
        raise SeedRefused("--payout-id must be a Stripe payout id (po_...) read from Stripe: the deposit is only created after the payout exists")
    return payout_id


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────────────────
def cmd_plan(out: Callable[[str], None]) -> int:
    p = planned_objects()
    out("QuickBooks sandbox books for the stripe-sandbox actual scenario (dry plan; nothing is read or written)")
    for a in p["accounts"]:
        out(f"  account   {a['role']:<20} {a['name']}  [{a['type']}]" + ("  (adopts the company's existing account)" if a["adopt"] else ""))
    for c in p["customers"]:
        out(f"  customer  {c['name']}")
    for i in p["invoices"]:
        out(f"  invoice   {i['doc']}  {ac.decimal_str(i['amount'])}")
    for x in p["payments"]:
        out(f"  receipt   {x['ref']}  {ac.decimal_str(x['amount'])}  -> {x['invoice']}")
    for m in p["credit_memos"]:
        out(f"  credit    {m['doc']}  {ac.decimal_str(m['amount'])}  tag {m['note']}")
    out(f"  deposit   (only with a verified payout) tag {PAYOUT_TAG}<po_...>;  amount {sbx.figures()['expected_net_payout']} "
        f"is the {sbx.PAYOUT_LABEL_UNVERIFIED} until the payout is read back from Stripe")
    return 0


def run(argv: Optional[List[str]] = None, *, env: Optional[Mapping[str, str]] = None, request: Callable = http_request,
        store: Optional[core.TokenStore] = None, out: Callable[[str], None] = print, today: Optional[str] = None) -> int:
    ap = argparse.ArgumentParser(prog="quickbooks_seed", description="Seed a QuickBooks SANDBOX company for the stripe-sandbox actual demo "
                                 "(dry run unless --apply; production is refused).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan", help="print what would be created (offline, no credentials)")
    b = sub.add_parser("books", help="accounts, customers, invoices, receipts, credit memo")
    b.add_argument("--apply", action="store_true", help="really write (sandbox only); the default is a read-only dry run")
    d = sub.add_parser("deposit", help="the payout bank deposit; needs the verified payout id")
    d.add_argument("--payout-id", required=True, help="the Stripe automatic payout id (po_...) once it exists and has been checked")
    d.add_argument("--payout-amount", default=sbx.figures()["expected_net_payout"],
                   help="the amount of the verified payout (defaults to the expected 9263.80; use what Stripe shows)")
    d.add_argument("--payout-date", default="", help="YYYY-MM-DD the deposit is dated (default: today)")
    d.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    e = dict(os.environ) if env is None else dict(env)
    if args.cmd == "plan":
        return cmd_plan(out)
    try:
        if args.cmd == "deposit":
            payout_id = check_payout_id(args.payout_id)
            amount = ac.to_minor(args.payout_amount)
            if amount <= 0:
                raise SeedRefused("the payout amount must be positive")
            date = args.payout_date or today or datetime.date.today().isoformat()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
                raise SeedRefused("--payout-date must be YYYY-MM-DD")
        client = build_client(e, request=request, store=store)
        s = Seeder(client, apply=args.apply, out=out)
        out("QuickBooks SANDBOX - " + ("APPLY: writing" if args.apply else "DRY RUN: reading only, nothing is written"))
        if args.cmd == "books":
            rep = s.books()
        else:
            out(f"payout {payout_id}: amount {ac.decimal_str(amount)} (taken from the operator, who has checked it against Stripe)")
            rep = s.deposit(payout_id, amount, date)
    except SeedRefused as ex:
        out(f"REFUSED: {ex}")
        return 2
    except core.QboError as ex:
        out(f"QuickBooks error ({ex.code}): {ex.detail}")
        return 1
    if rep.mismatches:
        out(f"{len(rep.mismatches)} object(s) disagree with the scenario and were left untouched")
        return 1
    if args.cmd == "books" and rep.env_lines and all(not v.startswith("<") for v in rep.env_lines.values()):
        out("\nexport these for the reconciliation provider (account ids are not secrets):")
        for k, v in rep.env_lines.items():
            out(f"  export {k}={v}")
    out(("applied: " if args.apply else "dry run: ") + f"{rep.created} created, "
        f"{sum(1 for o in rep.outcomes if o.status == 'exists')} already present, "
        f"{sum(1 for o in rep.outcomes if o.status == 'would-create')} would be created")
    return 0


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
