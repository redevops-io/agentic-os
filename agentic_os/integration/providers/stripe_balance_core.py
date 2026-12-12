"""Stripe payout / balance-transaction normalisation — pure, stdlib-only.

THIS FILE IS DELIBERATELY IDENTICAL in two repositories (agentic-os ``agentic_os/integration/providers/`` and
redevops-connectors ``redevops_connectors/providers/``); a test in each pins its sha256 so the copies cannot drift
unnoticed. It imports nothing from either package, which is what lets one copy serve both.

Everything a provider returns is untrusted data: ids, amounts and currencies are validated, strings are
length-limited and stripped of control characters, and anything that does not rebuild to the transaction's own
``net`` becomes an ``unknown`` line (the reconciliation engine treats an unknown component as a variance and refuses
to post) instead of being guessed into a known type.

Money is integer minor units throughout. Lines use the engine's vocabulary (agentic_os.integration.reconciliation):
``charge`` (+), ``fee`` (-), ``refund`` (-), ``dispute`` (-), ``adjustment`` (+, signed), plus ``unknown``.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Mapping, Optional

#: Fixture/runtime pin. Docs list this as the current version; override with STRIPE_API_VERSION ("" = account default).
STRIPE_API_VERSION = "2026-11-18.endive"
API_BASE = "https://api.stripe.com/v1"
PAGE_LIMIT = 100                   # Stripe's maximum page size
DEFAULT_MAX_PAGES = 100            # 10,000 objects; a larger result is refused, never silently cut

_ID = re.compile(r"^[A-Za-z0-9_]{3,80}$")
_CURRENCY = re.compile(r"^[a-z]{3}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")

# type contribution of each line kind to the payout net (mirrors reconciliation.TYPE_SIGN; ``adjustment`` is signed)
_SIGN = {"charge": 1, "fee": -1, "refund": -1, "dispute": -1, "adjustment": 1}
_FEE_TYPES = frozenset({"stripe_fee", "stripe_fx_fee", "tax_fee"})


class StripeShapeError(ValueError):
    """A provider answer is not the shape Stripe documents. Never swallowed: the caller maps it to SCHEMA_CHANGED."""


class StripeTruncated(StripeShapeError):
    """A list was still ``has_more`` when the page cap was reached. A partial payout would reconcile wrongly."""


def clean_text(value: Any, limit: int = 200) -> str:
    text = _CTRL.sub(" ", str(value if value is not None else ""))
    return text[:limit]


def _int(raw: Mapping, key: str, *, default: Optional[int] = None) -> int:
    v = raw.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int):
        raise StripeShapeError(f"{key!r} is not an integer amount")
    return v


def _ident(raw: Mapping, prefix: str) -> str:
    v = raw.get("id")
    if not isinstance(v, str) or not _ID.match(v) or not v.startswith(prefix):
        raise StripeShapeError(f"id is not a {prefix}… identifier")
    return v


def _currency(raw: Mapping) -> str:
    v = raw.get("currency")
    if not isinstance(v, str) or not _CURRENCY.match(v):
        raise StripeShapeError("currency is not a lower-case ISO code")
    return v


def normalise_payout(raw: Any) -> Dict[str, Any]:
    """A Stripe payout object → the fields reconciliation needs. ``automatic`` is required: a manual payout cannot be
    itemised by Stripe (``balance_transactions?payout=`` is for automatic payouts only)."""
    if not isinstance(raw, Mapping) or raw.get("object") not in (None, "payout"):
        raise StripeShapeError("not a payout object")
    automatic = raw.get("automatic")
    if not isinstance(automatic, bool):
        raise StripeShapeError("payout has no boolean 'automatic'")
    return {
        "id": _ident(raw, "po_"), "amount": _int(raw, "amount"), "currency": _currency(raw),
        "status": clean_text(raw.get("status"), 40), "automatic": automatic,
        "arrival_date": raw.get("arrival_date") if isinstance(raw.get("arrival_date"), int) else 0,
        "created": raw.get("created") if isinstance(raw.get("created"), int) else 0,
        "type": clean_text(raw.get("type"), 40), "method": clean_text(raw.get("method"), 40),
        "livemode": bool(raw.get("livemode")),
        "failure_code": clean_text(raw.get("failure_code"), 80),
    }


def _line(txn_id: str, suffix: str, kind: str, amount: int, currency: str, desc: str, source: str, cat: str) -> Dict[str, Any]:
    return {"id": txn_id + suffix, "type": kind, "amount": amount, "currency": currency,
            "description": clean_text(desc), "source": source, "balance_transaction": txn_id,
            "reporting_category": cat}


def normalise_balance_transaction(raw: Any, *, payout_id: str = "") -> List[Dict[str, Any]]:
    """One Stripe balance transaction → zero or more engine lines.

    A charge carries its processing fee in ``fee`` (not as a separate transaction), so it becomes a ``charge`` line of
    the gross ``amount`` plus a ``fee`` line; a dispute withdrawal likewise becomes ``dispute`` + ``fee`` (the dispute
    fee). Lines are checked against the transaction's own ``net``; a transaction that does not rebuild, or whose type
    is not one this connector understands (reserves, transfers, top-ups …), is emitted as one ``unknown`` line."""
    if not isinstance(raw, Mapping):
        raise StripeShapeError("balance transaction is not an object")
    txn_id = _ident(raw, "txn_")
    ttype = clean_text(raw.get("type"), 60)
    cat = clean_text(raw.get("reporting_category"), 60)
    amount, net = _int(raw, "amount"), _int(raw, "net")
    fee = _int(raw, "fee", default=0)
    cur = _currency(raw)
    desc = clean_text(raw.get("description"))
    src = raw.get("source")
    source = src if isinstance(src, str) and _ID.match(src) else ""

    if ttype == "payout" and source.startswith("po_") and (not payout_id or source == payout_id):
        return []                                    # the payout's own movement is not a component of itself

    lines: List[Dict[str, Any]] = []
    main: Optional[tuple] = None
    if ttype in ("charge", "payment") and amount > 0:
        main = ("charge", amount)
    elif ttype in ("refund", "payment_refund") and amount < 0:
        main = ("refund", -amount)
    elif ttype == "adjustment":
        if cat == "dispute" and amount < 0:
            main = ("dispute", -amount)
        else:                                        # incl. dispute_reversal (+): money returned, signed
            main = ("adjustment", amount)
    elif ttype in _FEE_TYPES and amount < 0 and fee == 0:
        main = ("fee", -amount)
    elif ttype in _FEE_TYPES or ttype in ("charge", "payment", "refund", "payment_refund"):
        main = ("unknown", amount)                   # right type, impossible sign
    else:
        main = ("unknown", amount)
        desc = clean_text(f"unsupported balance transaction type {ttype!r}: {desc}")
    if main[0] == "unknown":
        return [_line(txn_id, "", "unknown", net, cur, desc or f"unclassified {ttype}", source, cat)]

    lines.append(_line(txn_id, "", main[0], main[1], cur, desc, source, cat))
    if fee > 0:
        fd = raw.get("fee_details")
        fdesc = "; ".join(clean_text(d.get("description"), 80) for d in fd if isinstance(d, Mapping)) \
            if isinstance(fd, list) else ""
        lines.append(_line(txn_id, ":fee", "fee", fee, cur, fdesc or "stripe fee", source, cat))
    elif fee < 0:                                    # a fee returned to the balance
        lines.append(_line(txn_id, ":fee", "adjustment", -fee, cur, "fee credit", source, cat))

    rebuilt = sum(_SIGN[ln["type"]] * ln["amount"] for ln in lines)
    if rebuilt != net:
        return [_line(txn_id, "", "unknown", net, cur,
                      f"does not rebuild: components {rebuilt} vs net {net} ({ttype})", source, cat)]
    return lines


def normalise_balance_transactions(raws: List[Any], *, payout_id: str = "") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    currencies = set()
    for r in raws:
        for ln in normalise_balance_transaction(r, payout_id=payout_id):
            if ln["id"] in seen:
                raise StripeShapeError(f"duplicate balance transaction line {ln['id']!r}")
            seen.add(ln["id"])
            currencies.add(ln["currency"])
            out.append(ln)
    if len(currencies) > 1:
        raise StripeShapeError("a payout mixes currencies: " + ",".join(sorted(currencies)))
    return out


def paginate(fetch: Callable[[str], Mapping], *, max_pages: int = DEFAULT_MAX_PAGES) -> List[Any]:
    """Follow Stripe's cursor pagination. ``fetch(starting_after)`` returns one page (``''`` for the first). Raises
    :class:`StripeTruncated` rather than return a partial list, and refuses a cursor that does not advance."""
    items: List[Any] = []
    cursor = ""
    for _ in range(max(1, max_pages)):
        page = fetch(cursor)
        data = page.get("data") if isinstance(page, Mapping) else None
        if not isinstance(data, list):
            raise StripeShapeError("list answer has no data array")
        items.extend(data)
        has_more = page.get("has_more")
        if not isinstance(has_more, bool):
            raise StripeShapeError("list answer has no boolean has_more")
        if not has_more:
            return items
        last = data[-1].get("id") if data and isinstance(data[-1], Mapping) else ""
        if not isinstance(last, str) or not last or last == cursor:
            raise StripeShapeError("pagination cursor does not advance")
        cursor = last
    raise StripeTruncated(f"still has_more after {max_pages} pages ({len(items)} objects); refusing a partial list")


def stripe_error_message(body: Any) -> str:
    """``{"error": {"type", "code", "message"}}`` → a short, control-character-free message (never echoes headers)."""
    if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
        e = body["error"]
        return clean_text(e.get("message") or e.get("code") or e.get("type") or "error", 200)
    return ""
