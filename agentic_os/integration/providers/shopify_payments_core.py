"""Shopify Payments payout / balance-transaction reads — pure, stdlib-only, READ-ONLY by construction.

THIS FILE IS DELIBERATELY IDENTICAL in two repositories (agentic-os ``agentic_os/integration/providers/`` and
redevops-connectors ``redevops_connectors/providers/``); a test in each pins its sha256 so the copies cannot drift
unnoticed. It imports nothing from either package, which is what lets one copy serve both.

What lives here
  * the GraphQL documents (all ``query``; a guard refuses anything else) and a client loop that owns the cost-based rate
    limit handling (``extensions.cost.throttleStatus``, ``THROTTLED``, ``MAX_COST_EXCEEDED``), retries and the error taxonomy;
  * cursor pagination that refuses to return a partial list;
  * normalisation of payouts, balance transactions and disputes into integer minor units and the reconciliation engine's
    vocabulary (``charge`` + / ``fee`` - / ``refund`` - / ``dispute`` - / ``adjustment`` signed, plus ``unknown``).

Everything a provider returns is untrusted data: ids, amounts and currencies are validated, strings are length-limited and
stripped of control characters, and anything that does not rebuild to the transaction's own ``net`` (or whose Shopify type
this connector does not understand: reserves, holds, lending, shipping labels, ...) becomes an ``unknown`` line. The engine
treats an unknown component as a variance and refuses to post, so nothing is ever guessed into a known type.

Facts that come from Shopify's documentation (Admin GraphQL 2026-10, read 2026-12-12) are marked ``DOC``; facts that the
documentation does not settle and that nobody has yet observed on a live store are marked ``UNCONFIRMED``. Nothing here has
been run against a live Shopify store: payouts cannot exist on a development store (see docs/SHOPIFY_PAYOUTS_INTEGRATION.md).
"""
from __future__ import annotations

import json
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

#: DOC: the latest stable Admin API version on the reference pages read. Quarterly; callers may pin another ``YYYY-MM``.
API_VERSION = "2026-10"
PAGE_LIMIT = 50               # balance transactions per page (estimated cost ~6 points per node, well under the 1,000 single-query cap)
PAYOUT_PAGE_LIMIT = 25        # payouts per page (each node carries the summary: ~15 points per node)
DEFAULT_MAX_PAGES = 100       # 5,000 balance transactions; a larger payout is refused, never silently cut (DOC: pagination caps at 25,000)
MAX_ATTEMPTS = 5
MAX_WAIT_SECONDS = 30.0       # never sleep longer than this for one throttle/backoff
MIN_PAGE_LIMIT = 5

#: DOC (scopes table): the minimum read scopes, and nothing that writes. ``read_orders`` / ``read_all_orders`` are NOT requested:
#: the order a balance transaction belongs to is reached through ``associatedOrder { id name }``, which needs none of them.
REQUIRED_SCOPES: Tuple[str, ...] = ("read_shopify_payments_payouts", "read_shopify_payments_accounts")
OPTIONAL_SCOPES: Tuple[str, ...] = ("read_shopify_payments_disputes",)
#: DOC: ``read_shopify_payments`` is also accepted for the account; it is marked "Shopify approval required" and is not requested.

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_SHOP = re.compile(r"[a-z0-9][a-z0-9\-]*\.myshopify\.com")     # DOC (authorization code grant): the shop host regex, anchored
_VERSION = re.compile(r"\d{4}-(01|04|07|10)")
_GID = re.compile(r"gid://shopify/(ShopifyPaymentsPayout|ShopifyPaymentsBalanceTransaction|ShopifyPaymentsDispute)/([0-9]{1,20})")
_PAYOUT_REF = re.compile(r"spo_([0-9]{1,20})")
_TXN_REF = re.compile(r"sbt_([0-9]{1,20})(:fee)?")
_CURSOR = re.compile(r"[A-Za-z0-9+/=_\-.:]{1,512}")
_AMOUNT = re.compile(r"-?[0-9]{1,15}(\.[0-9]{1,6})?")
_CURRENCY = re.compile(r"[A-Z]{3}")
_FILTER = re.compile(r"(status:(paid|scheduled|failed|canceled)|currency:[a-z]{3}|issued_at:[<>]=?[0-9]{4}-[0-9]{2}-[0-9]{2}|"
                     r"payments_transfer_id:[0-9]{1,20})")

#: ISO 4217 minor-unit exponents other than 2.
_EXP0 = frozenset({"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"})
_EXP3 = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})

# type contribution of each line kind to the payout net (mirrors reconciliation.TYPE_SIGN; ``adjustment`` is signed)
_SIGN = {"charge": 1, "fee": -1, "refund": -1, "dispute": -1, "adjustment": 1}
_FEE_ONLY_TYPES = frozenset({"STRIPE_FEE", "REFERRAL_FEE", "REFERRAL_FEE_TAX", "CHARGEBACK_FEE"})
_SIGNED_ADJUSTMENT_TYPES = frozenset({"ADJUSTMENT", "CHARGE_ADJUSTMENT"})
_CREDIT_ADJUSTMENT_TYPES = frozenset({"DISPUTE_REVERSAL", "CHARGEBACK_FEE_REFUND", "APPLICATION_FEE_REFUND"})


_UNDERSTOOD = (_FEE_ONLY_TYPES | _SIGNED_ADJUSTMENT_TYPES | _CREDIT_ADJUSTMENT_TYPES
               | frozenset({"CHARGE", "REFUND", "REFUND_ADJUSTMENT", "DISPUTE_WITHDRAWAL"}))


class ShopifyShapeError(ValueError):
    """A provider answer is not the shape Shopify documents. Never swallowed: the caller maps it to SCHEMA_CHANGED."""


class ShopifyTruncated(ShopifyShapeError):
    """A connection still had a next page when the page cap was reached. A partial payout would reconcile wrongly."""


class ShopifyApiError(Exception):
    """The request did not produce an answer. ``kind`` is one of: auth, permission, not_found, rate_limited, unavailable,
    timeout, max_cost, graphql, no_payments_account, unsupported. ``message`` is control-character-free and never carries a
    credential (this module never sees one)."""

    def __init__(self, kind: str, message: str, status: int = 0) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind, self.message, self.status = kind, message, status


def clean_text(value: Any, limit: int = 200) -> str:
    return _CTRL.sub(" ", str(value if value is not None else ""))[:limit]


# ── addressing ──────────────────────────────────────────────────────────────────────────────────────────
def valid_shop(shop: Any) -> str:
    """The shop's ``*.myshopify.com`` host, or :class:`ShopifyShapeError`. This is the host a credential is sent to, so it is
    matched whole (an attacker host such as ``x.myshopify.com.evil.example`` does not pass)."""
    text = str(shop or "").strip().lower()
    if not _SHOP.fullmatch(text):
        raise ShopifyShapeError("shop is not a <name>.myshopify.com host")
    return text


def endpoint(shop: Any, version: str = API_VERSION) -> str:
    if not _VERSION.fullmatch(str(version)):
        raise ShopifyShapeError("API version is not a quarterly YYYY-MM release")
    return f"https://{valid_shop(shop)}/admin/api/{version}/graphql.json"


def payout_ref(gid: Any) -> str:
    m = _GID.fullmatch(str(gid or ""))
    if not m or m.group(1) != "ShopifyPaymentsPayout":
        raise ShopifyShapeError("id is not a ShopifyPaymentsPayout gid")
    return "spo_" + m.group(2)


def payout_gid(ref: Any) -> str:
    m = _PAYOUT_REF.fullmatch(str(ref or ""))
    if not m:
        raise ShopifyShapeError("payout id is not an spo_<digits> reference")
    return "gid://shopify/ShopifyPaymentsPayout/" + m.group(1)


def txn_ref(gid: Any) -> str:
    m = _GID.fullmatch(str(gid or ""))
    if not m or m.group(1) != "ShopifyPaymentsBalanceTransaction":
        raise ShopifyShapeError("id is not a ShopifyPaymentsBalanceTransaction gid")
    return "sbt_" + m.group(2)


def txn_gid(ref: Any) -> str:
    m = _TXN_REF.fullmatch(str(ref or ""))
    if not m:
        raise ShopifyShapeError("balance transaction id is not an sbt_<digits> reference")
    return "gid://shopify/ShopifyPaymentsBalanceTransaction/" + m.group(1)


def is_payout_ref(ref: Any) -> bool:
    return bool(_PAYOUT_REF.fullmatch(str(ref or "")))


def is_txn_ref(ref: Any) -> bool:
    return bool(_TXN_REF.fullmatch(str(ref or "")))


# ── the documents: every one is a read-only ``query`` ───────────────────────────────────────────────────────
_MONEY = "{ amount currencyCode }"
_PAYOUT_FIELDS = (
    "id legacyResourceId issuedAt status transactionType net " + _MONEY + " summary { "
    + " ".join(f"{f} {_MONEY}" for f in ("chargesFee", "chargesGross", "refundsFee", "refundsFeeGross", "adjustmentsFee",
                                         "adjustmentsGross", "reservedFundsFee", "reservedFundsGross")) + " }")
_TXN_FIELDS = ("id type amount " + _MONEY + " fee " + _MONEY + " net " + _MONEY + " transactionDate test sourceId "
               "sourceOrderTransactionId sourceType adjustmentReason associatedOrder { id name } associatedPayout { id status }")
_DISPUTE_FIELDS = ("id legacyResourceId amount " + _MONEY + " status type initiatedAt finalizedOn evidenceDueBy "
                   "reasonDetails { reason networkReasonCode }")
_PAGE_INFO = "pageInfo { hasNextPage endCursor }"

QUERIES: Dict[str, str] = {
    # identity + scope smoke: ``shop`` needs no scope; ``shopifyPaymentsAccount`` proves the payments scopes (null on a shop without Shopify Payments)
    "connect": "query ShopifyConnect { shop { id name myshopifyDomain currencyCode } "
               "shopifyPaymentsAccount { id activated defaultCurrency country } }",
    # DOC: ShopifyPaymentsPayout is a global-id object; UNCONFIRMED that it resolves through ``node(id:)`` on a live store
    "payout": "query ShopifyPayout($id: ID!) { node(id: $id) { ... on ShopifyPaymentsPayout { " + _PAYOUT_FIELDS + " } } }",
    "payouts": "query ShopifyPayouts($first: Int!, $after: String, $query: String) { shopifyPaymentsAccount { id payouts("
               "first: $first, after: $after, query: $query, sortKey: ISSUED_AT, reverse: true) { edges { cursor node { "
               + _PAYOUT_FIELDS + " } } " + _PAGE_INFO + " } } }",
    # DOC: ``query`` filter ``payments_transfer_id``; UNCONFIRMED that it is the payout's legacy id (every node is re-checked against the payout gid)
    "balance_transactions": "query ShopifyBalanceTransactions($first: Int!, $after: String, $query: String) { shopifyPaymentsAccount { id "
                            "balanceTransactions(first: $first, after: $after, query: $query, hideTransfers: true) { edges { cursor node { "
                            + _TXN_FIELDS + " } } " + _PAGE_INFO + " } } }",
    "balance_transaction": "query ShopifyBalanceTransaction($id: ID!) { node(id: $id) { ... on ShopifyPaymentsBalanceTransaction { "
                           + _TXN_FIELDS + " } } }",
    "disputes": "query ShopifyDisputes($first: Int!, $after: String, $query: String) { shopifyPaymentsAccount { id disputes("
                "first: $first, after: $after, query: $query) { edges { cursor node { " + _DISPUTE_FIELDS + " } } " + _PAGE_INFO + " } } }",
}
#: estimated query cost per page from Shopify's documented rules (object 1 point, scalar 0, connection = first x child): NOT measured.
EST_COST: Dict[str, int] = {"connect": 4, "payout": 16, "payouts": PAYOUT_PAGE_LIMIT * 15 + 5, "balance_transactions": PAGE_LIMIT * 6 + 5,
                            "balance_transaction": 8, "disputes": PAGE_LIMIT * 5 + 5}

_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def assert_read_only(document: str) -> None:
    """Refuse any GraphQL document that is not a plain ``query``: the operation must start with ``query`` and the words
    ``mutation`` and ``subscription`` must appear nowhere (strings and comments are removed first). This guards the module's own
    constants and anything a future edit adds to :data:`QUERIES`; caller-supplied values never enter a document (they travel as
    variables), so a caller cannot make the connector send another operation."""
    stripped = _STRING.sub('""', re.sub(r"#[^\n]*", "", document))
    words = _WORD.findall(stripped)
    if not words or words[0] != "query":
        raise ShopifyApiError("unsupported", "the document is not a query")
    if any(w in ("mutation", "subscription") for w in words):
        raise ShopifyApiError("unsupported", "the document contains a mutation or subscription")


for _name, _doc in QUERIES.items():
    assert_read_only(_doc)


def request_body(name: str, variables: Optional[Mapping[str, Any]] = None) -> bytes:
    """The JSON body for one of the named documents. An unknown name is refused: there is no way to send a document that is not
    in :data:`QUERIES`."""
    doc = QUERIES.get(name)
    if doc is None:
        raise ShopifyApiError("unsupported", f"no such read operation {clean_text(name, 40)!r}")
    assert_read_only(doc)
    return json.dumps({"query": doc, "variables": dict(variables or {})}, separators=(",", ":")).encode("utf-8")


# ── money ───────────────────────────────────────────────────────────────────────────────────────────────
def exponent(currency: str) -> int:
    return 0 if currency in _EXP0 else 3 if currency in _EXP3 else 2


def minor_units(money: Any, what: str = "amount") -> Tuple[int, str]:
    """``{amount: "123.45", currencyCode: "USD"}`` -> ``(12345, "usd")``. DOC: MoneyV2.amount is a Decimal serialised as a string.
    A number (which a JSON parser would have made a float), a third decimal on a two-decimal currency, or a malformed currency is
    refused, never rounded."""
    if not isinstance(money, Mapping):
        raise ShopifyShapeError(f"{what} is not a money object")
    amount, cur = money.get("amount"), money.get("currencyCode")
    if isinstance(amount, Decimal):
        amount = format(amount, "f")
    if not isinstance(amount, str) or not _AMOUNT.fullmatch(amount):
        raise ShopifyShapeError(f"{what} amount is not a decimal string")
    if not isinstance(cur, str) or not _CURRENCY.fullmatch(cur):
        raise ShopifyShapeError(f"{what} currencyCode is not an upper-case ISO code")
    try:
        scaled = Decimal(amount).scaleb(exponent(cur))
    except InvalidOperation:
        raise ShopifyShapeError(f"{what} amount is not a decimal") from None
    if scaled != scaled.to_integral_value():
        raise ShopifyShapeError(f"{what} has more decimals than {cur} allows")
    return int(scaled), cur.lower()


# ── normalisation ───────────────────────────────────────────────────────────────────────────────────────
_PAYOUT_STATUSES = {"PAID": "paid", "SCHEDULED": "scheduled", "FAILED": "failed", "CANCELED": "canceled", "IN_TRANSIT": "in_transit"}
_SUMMARY_FIELDS = ("chargesFee", "chargesGross", "refundsFee", "refundsFeeGross", "adjustmentsFee", "adjustmentsGross",
                   "reservedFundsFee", "reservedFundsGross")


def normalise_payout(raw: Any) -> Dict[str, Any]:
    """A ShopifyPaymentsPayout -> the fields reconciliation needs. ``itemisable`` is False for a payout that moved nothing to the
    bank (failed, canceled) and for a WITHDRAWAL (funds moving back into Shopify Payments): neither has a bank deposit to tie to, so
    asking for their lines is refused rather than answered with a list that looks reconciled."""
    if not isinstance(raw, Mapping):
        raise ShopifyShapeError("not a payout object")
    ref = payout_ref(raw.get("id"))
    net, cur = minor_units(raw.get("net"), "payout net")
    status_raw = raw.get("status")
    status = _PAYOUT_STATUSES.get(status_raw) if isinstance(status_raw, str) else None
    if status is None:
        raise ShopifyShapeError("payout status is not a documented value")
    ttype = raw.get("transactionType")
    if not isinstance(ttype, str) or not re.fullmatch(r"[A-Z_]{1,40}", ttype):
        raise ShopifyShapeError("payout transactionType is not an enum value")
    summary: Dict[str, int] = {}
    s = raw.get("summary")
    if isinstance(s, Mapping):
        for f in _SUMMARY_FIELDS:
            if f in s:
                v, c = minor_units(s[f], f"summary.{f}")
                if c != cur:
                    raise ShopifyShapeError("payout summary is in another currency")
                summary[f] = v
    issued = raw.get("issuedAt")
    return {
        "id": ref, "legacy_id": ref[4:], "amount": net, "currency": cur, "status": status, "transaction_type": ttype.lower(),
        "settled": status == "paid", "itemisable": ttype == "DEPOSIT" and status in ("paid", "scheduled", "in_transit"),
        "issued_at": clean_text(issued, 40) if isinstance(issued, str) else "", "summary": summary,
    }


def _line(txn_id: str, suffix: str, kind: str, amount: int, currency: str, desc: str, ctx: Mapping[str, Any]) -> Dict[str, Any]:
    out = {"id": txn_id + suffix, "type": kind, "amount": amount, "currency": currency, "description": clean_text(desc),
           "source": ctx["source"], "balance_transaction": txn_id, "shopify_type": ctx["type"], "source_type": ctx["source_type"],
           "test": ctx["test"]}
    if ctx["order"]:
        out["order"] = ctx["order"]
    return out


def normalise_balance_transaction(raw: Any, *, payout_gid_expected: str = "") -> List[Dict[str, Any]]:
    """One ShopifyPaymentsBalanceTransaction -> zero or more engine lines.

    DOC: ``net`` is the amount contributing to the merchant's balance and ``fee`` is the fee amount contributing to the
    transaction, so a charge of 100.00 with a 3.20 fee has ``amount`` 100.00, ``fee`` 3.20, ``net`` 96.80 and becomes a ``charge``
    line and a ``fee`` line. Lines are checked against the transaction's own ``net`` (``net == amount - fee`` must hold, and the
    lines must rebuild to it); otherwise one ``unknown`` line carrying ``net`` is emitted. UNCONFIRMED against a live store: the
    sign convention of ``fee`` on refunds and disputes; a convention that differs lands in the ``unknown`` branch, not in a wrong
    type.

    If ``payout_gid_expected`` is given the transaction must belong to that payout: a filter that Shopify ignored (or mis-applied)
    is an error, never a payout that quietly includes someone else's transactions."""
    if not isinstance(raw, Mapping):
        raise ShopifyShapeError("balance transaction is not an object")
    tid = txn_ref(raw.get("id"))
    ttype = raw.get("type")
    if not isinstance(ttype, str) or not re.fullmatch(r"[A-Z_]{1,60}", ttype):
        raise ShopifyShapeError("balance transaction type is not an enum value")
    amount, cur = minor_units(raw.get("amount"), "amount")
    fee, cf = minor_units(raw.get("fee"), "fee")
    net, cn = minor_units(raw.get("net"), "net")
    if not (cur == cf == cn):
        raise ShopifyShapeError("a balance transaction mixes currencies")
    assoc = raw.get("associatedPayout")
    assoc_id = assoc.get("id") if isinstance(assoc, Mapping) else None
    if payout_gid_expected and assoc_id != payout_gid_expected:
        raise ShopifyShapeError("balance transaction belongs to another payout than the one requested")
    test = raw.get("test")
    if not isinstance(test, bool):
        raise ShopifyShapeError("balance transaction has no boolean 'test'")
    src_id = raw.get("sourceId")
    st = raw.get("sourceType")
    order = raw.get("associatedOrder")
    ctx = {"source": clean_text(src_id, 24) if isinstance(src_id, (str, int)) and not isinstance(src_id, bool) else "",
           "type": ttype.lower(), "source_type": clean_text(st, 40).lower() if isinstance(st, str) else "", "test": test,
           "order": clean_text(order.get("name"), 40) if isinstance(order, Mapping) and isinstance(order.get("name"), str) else ""}

    if ttype == "TRANSFER" and assoc_id and (not payout_gid_expected or assoc_id == payout_gid_expected):
        return []                                    # the payout's own movement is not a component of itself

    if net != amount - fee:
        return [_line(tid, "", "unknown", net, cur, f"net does not equal amount minus fee ({ttype})", ctx)]

    main: Tuple[str, int]
    if ttype == "CHARGE" and amount > 0:
        main = ("charge", amount)
    elif ttype in ("REFUND", "REFUND_ADJUSTMENT") and amount < 0:
        main = ("refund", -amount)
    elif ttype == "REFUND_ADJUSTMENT" or ttype in _SIGNED_ADJUSTMENT_TYPES:
        main = ("adjustment", amount)
    elif ttype == "DISPUTE_WITHDRAWAL" and amount < 0:
        main = ("dispute", -amount)
    elif ttype in _CREDIT_ADJUSTMENT_TYPES and amount > 0:
        main = ("adjustment", amount)
    elif ttype in _FEE_ONLY_TYPES and amount < 0 and fee == 0:
        main = ("fee", -amount)
    else:
        what = "unsupported" if ttype not in _UNDERSTOOD else "impossible sign for"
        return [_line(tid, "", "unknown", net, cur, f"{what} balance transaction type {ttype}", ctx)]

    desc = f"{ttype.lower()}" + (f" {ctx['order']}" if ctx["order"] else "")
    reason = raw.get("adjustmentReason")
    if main[0] == "adjustment" and isinstance(reason, str) and reason:
        desc += ": " + clean_text(reason, 120)
    lines = [_line(tid, "", main[0], main[1], cur, desc, ctx)]
    if fee > 0:
        lines.append(_line(tid, ":fee", "fee", fee, cur, f"shopify payments fee ({ttype.lower()})", ctx))
    elif fee < 0:                                    # a fee returned to the balance
        lines.append(_line(tid, ":fee", "adjustment", -fee, cur, "fee credit", ctx))
    if sum(_SIGN[ln["type"]] * ln["amount"] for ln in lines) != net:
        return [_line(tid, "", "unknown", net, cur, f"does not rebuild to net ({ttype})", ctx)]
    return lines


def normalise_balance_transactions(raws: List[Any], *, payout_gid_expected: str = "") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    currencies = set()
    for r in raws:
        for ln in normalise_balance_transaction(r, payout_gid_expected=payout_gid_expected):
            if ln["id"] in seen:
                raise ShopifyShapeError(f"duplicate balance transaction line {ln['id']!r}")
            seen.add(ln["id"])
            currencies.add(ln["currency"])
            out.append(ln)
    if len(currencies) > 1:
        raise ShopifyShapeError("a payout mixes currencies: " + ",".join(sorted(currencies)))
    return out


def summary_check(payout: Mapping[str, Any], lines: List[Mapping[str, Any]]) -> Dict[str, Any]:
    """An independent leg: Shopify's own payout summary against the lines. ``chargesGross`` must equal the charge lines and
    ``chargesFee`` the fee lines that belong to charges. Compared as magnitudes because the sign convention of ``summary`` is
    UNCONFIRMED. ``result`` is ``consistent``, ``mismatch`` or ``not_compared`` (no summary). A mismatch does not change a line;
    the provider reports it beside them so a person sees the disagreement."""
    s = payout.get("summary") or {}
    if "chargesGross" not in s or "chargesFee" not in s:
        return {"result": "not_compared", "mismatches": []}
    gross = sum(ln["amount"] for ln in lines if ln["type"] == "charge")
    fees = sum(ln["amount"] for ln in lines if ln["type"] == "fee" and ln.get("shopify_type") == "charge")
    mism = []
    if abs(s["chargesGross"]) != gross:
        mism.append({"field": "chargesGross", "summary": abs(s["chargesGross"]), "lines": gross})
    if abs(s["chargesFee"]) != fees:
        mism.append({"field": "chargesFee", "summary": abs(s["chargesFee"]), "lines": fees})
    return {"result": "mismatch" if mism else "consistent", "mismatches": mism}


def normalise_dispute(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ShopifyShapeError("not a dispute object")
    m = _GID.fullmatch(str(raw.get("id") or ""))
    if not m or m.group(1) != "ShopifyPaymentsDispute":
        raise ShopifyShapeError("id is not a ShopifyPaymentsDispute gid")
    amount, cur = minor_units(raw.get("amount"), "dispute amount")
    reason = raw.get("reasonDetails")
    return {
        "id": "sdp_" + m.group(2), "amount": amount, "currency": cur,
        "status": clean_text(raw.get("status"), 40).lower(), "type": clean_text(raw.get("type"), 40).lower(),
        "reason": clean_text(reason.get("reason"), 60).lower() if isinstance(reason, Mapping) else "",
        "network_reason_code": clean_text(reason.get("networkReasonCode"), 20) if isinstance(reason, Mapping) else "",
        "initiated_at": clean_text(raw.get("initiatedAt"), 40), "finalized_on": clean_text(raw.get("finalizedOn"), 40),
        "evidence_due_by": clean_text(raw.get("evidenceDueBy"), 40),
    }


# ── query filters (the only text that is built, from a closed grammar) ──────────────────────────────────────
def search_filter(*parts: str) -> str:
    """Join already-validated filter terms. Every term must match the closed grammar of :data:`_FILTER`; anything else is refused,
    so a caller cannot widen the search or smuggle another term into it."""
    for p in parts:
        if not _FILTER.fullmatch(p):
            raise ShopifyShapeError("search filter term is outside the allowed grammar")
    return " ".join(parts)


def payout_transactions_filter(payout_ref_: str) -> str:
    if not is_payout_ref(payout_ref_):
        raise ShopifyShapeError("payout id is not an spo_<digits> reference")
    return search_filter("payments_transfer_id:" + payout_ref_[4:])


# ── the client loop: throttling, retries, error taxonomy ────────────────────────────────────────────────────
Send = Callable[[bytes], Tuple[int, Any]]


def plan_wait(throttle: Optional[Mapping[str, Any]], needed: float) -> float:
    """Seconds to wait until the bucket holds ``needed`` points, from ``extensions.cost.throttleStatus``
    (``currentlyAvailable``, ``restoreRate``). DOC: the bucket refills at ``restoreRate`` points per second. Capped."""
    try:
        avail, rate = float(throttle["currentlyAvailable"]), float(throttle["restoreRate"])  # type: ignore[index]
    except (TypeError, KeyError, ValueError):
        return 1.0                                   # DOC: "the recommended backoff time is one second"
    if rate <= 0:
        return 1.0
    return max(0.0, min(MAX_WAIT_SECONDS, (needed - avail) / rate))


class GraphQLClient:
    """Runs the named read documents through an injected ``send(body) -> (http_status, parsed_json)``.

    It owns rate-limit handling so both repositories behave identically: it remembers the last ``throttleStatus`` and waits before
    a request that the bucket cannot pay for, retries ``THROTTLED`` (and HTTP 429/5xx/no-response) with a bounded backoff, and raises
    ``max_cost`` (the caller halves its page size) for ``MAX_COST_EXCEEDED``. It never sends anything but a document from
    :data:`QUERIES` (see :func:`request_body`)."""

    def __init__(self, send: Send, *, sleep: Callable[[float], None] = time.sleep, max_attempts: int = MAX_ATTEMPTS) -> None:
        self._send, self._sleep, self._max = send, sleep, max(1, max_attempts)
        self.throttle: Optional[Dict[str, Any]] = None
        self.last_errors: List[Dict[str, Any]] = []
        self.requests = 0

    def run(self, name: str, variables: Optional[Mapping[str, Any]] = None, *, allow_partial: bool = False) -> Mapping[str, Any]:
        body = request_body(name, variables)
        est = EST_COST.get(name, 0)
        for attempt in range(self._max):
            if self.throttle and est and float(self.throttle.get("currentlyAvailable", est)) < est:
                self._sleep(plan_wait(self.throttle, est))
            self.requests += 1
            try:
                status, answer = self._send(body)
            except TimeoutError:
                if attempt + 1 < self._max:
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise ShopifyApiError("timeout", "the request timed out") from None
            if status in (0, 429, 599) or status >= 500:
                if attempt + 1 < self._max:
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise ShopifyApiError("rate_limited" if status == 429 else "unavailable", f"http {status}", status)
            if status != 200:
                raise _http_error(status)
            if not isinstance(answer, Mapping):
                raise ShopifyApiError("graphql", "the answer is not a JSON object", status)
            self._note_cost(answer)
            errors = answer.get("errors")
            self.last_errors = [e for e in errors if isinstance(e, Mapping)] if isinstance(errors, list) else []
            if errors:
                code = _first_code(self.last_errors)
                if code == "THROTTLED":
                    if attempt + 1 < self._max:
                        self._sleep(plan_wait(self.throttle, est or 1))
                        continue
                    raise ShopifyApiError("rate_limited", "throttled after retries", 200)
                if code == "MAX_COST_EXCEEDED":
                    raise ShopifyApiError("max_cost", "the query exceeds the single query max cost", 200)
                if not (allow_partial and isinstance(answer.get("data"), Mapping)):
                    kind = "permission" if code in ("ACCESS_DENIED", "SHOP_INACTIVE") else "graphql"
                    raise ShopifyApiError(kind, clean_text(_first_message(self.last_errors) or code or "graphql error"), 200)
            data = answer.get("data")
            if not isinstance(data, Mapping):
                raise ShopifyApiError("graphql", "the answer has no data object", 200)
            return data
        raise ShopifyApiError("unavailable", "no answer")  # pragma: no cover

    def _note_cost(self, answer: Mapping[str, Any]) -> None:
        ext = answer.get("extensions")
        cost = ext.get("cost") if isinstance(ext, Mapping) else None
        ts = cost.get("throttleStatus") if isinstance(cost, Mapping) else None
        if isinstance(ts, Mapping):
            try:
                self.throttle = {"currentlyAvailable": float(ts["currentlyAvailable"]), "restoreRate": float(ts["restoreRate"]),
                                 "maximumAvailable": float(ts.get("maximumAvailable", 0))}
            except (KeyError, TypeError, ValueError):
                pass

    # ── connections ────────────────────────────────────────────────────────────────────────────────────
    def connection(self, name: str, variables: Mapping[str, Any], field: str, *, first: int, max_pages: int = DEFAULT_MAX_PAGES) -> List[Any]:
        """Every node of ``shopifyPaymentsAccount.<field>``, following ``pageInfo`` cursors to the end. A page that is too costly is
        retried with half the page size (down to :data:`MIN_PAGE_LIMIT`); a connection still open after ``max_pages`` raises
        :class:`ShopifyTruncated`; a cursor that does not advance raises :class:`ShopifyShapeError`."""
        items: List[Any] = []
        cursor, size = "", int(first)
        for _ in range(max(1, max_pages)):
            vars_ = {**variables, "first": size, "after": cursor or None}
            try:
                data = self.run(name, vars_)
            except ShopifyApiError as e:
                if e.kind == "max_cost" and size > MIN_PAGE_LIMIT:
                    size = max(MIN_PAGE_LIMIT, size // 2)
                    continue
                raise
            acct = data.get("shopifyPaymentsAccount")
            if acct is None:
                raise ShopifyApiError("no_payments_account", "this shop has no Shopify Payments account visible to the app")
            conn = acct.get(field) if isinstance(acct, Mapping) else None
            if not isinstance(conn, Mapping) or not isinstance(conn.get("edges"), list):
                raise ShopifyShapeError(f"{field} is not a connection")
            for edge in conn["edges"]:
                if not isinstance(edge, Mapping) or not isinstance(edge.get("node"), Mapping):
                    raise ShopifyShapeError(f"{field} edge has no node")
                items.append(edge["node"])
            info = conn.get("pageInfo")
            if not isinstance(info, Mapping) or not isinstance(info.get("hasNextPage"), bool):
                raise ShopifyShapeError(f"{field} has no boolean hasNextPage")
            if not info["hasNextPage"]:
                return items
            nxt = info.get("endCursor")
            if not isinstance(nxt, str) or not _CURSOR.fullmatch(nxt) or nxt == cursor:
                raise ShopifyShapeError("pagination cursor does not advance")
            cursor = nxt
        raise ShopifyTruncated(f"still has a next page after {max_pages} pages ({len(items)} objects); refusing a partial list")


def _first_code(errors: List[Mapping[str, Any]]) -> str:
    for e in errors:
        ext = e.get("extensions")
        if isinstance(ext, Mapping) and isinstance(ext.get("code"), str):
            return ext["code"]
    return ""


def _first_message(errors: List[Mapping[str, Any]]) -> str:
    for e in errors:
        if isinstance(e.get("message"), str):
            return e["message"]
    return ""


def _http_error(status: int) -> ShopifyApiError:
    kind = {401: "auth", 402: "permission", 403: "permission", 404: "not_found", 423: "permission"}.get(status, "unavailable" if status >= 300 else "graphql")
    return ShopifyApiError(kind, f"http {status}", status)


# ── connect/identity ────────────────────────────────────────────────────────────────────────────────────
def normalise_connect(data: Mapping[str, Any], errors: List[Mapping[str, Any]]) -> Dict[str, Any]:
    """The identity answer of the ``connect`` document. ``payments_scope`` is False when Shopify refused the account (scopes not
    granted); ``payments_account`` is False when the shop simply has no Shopify Payments account (always the case on a development
    store: Shopify does not generate payouts there)."""
    shop = data.get("shop")
    if not isinstance(shop, Mapping):
        raise ShopifyShapeError("no shop object")
    denied = _first_code(list(errors)) == "ACCESS_DENIED"
    acct = data.get("shopifyPaymentsAccount")
    return {"shop": clean_text(shop.get("myshopifyDomain"), 80), "name": clean_text(shop.get("name"), 80),
            "currency": clean_text(shop.get("currencyCode"), 3), "payments_scope": not denied,
            "payments_account": isinstance(acct, Mapping), "payments_activated": bool(acct.get("activated")) if isinstance(acct, Mapping) else False}
