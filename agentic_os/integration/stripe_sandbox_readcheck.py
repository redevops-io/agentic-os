"""Read-only check of a real Stripe TEST account against the seeded scenario figures (:mod:`.stripe_sandbox_actual`).

    STRIPE_ALLOW_TEST_SECRET_KEY=1 STRIPE_API_KEY=... python -m agentic_os.integration.stripe_sandbox_readcheck

GET requests only (the provider has no other method). With a full ``sk_test_`` key the provider's first call is ``GET /v1/balance`` and
must say ``livemode: false``; this tool prints that result, then the account's balance transactions compared with the scenario, as
amounts and counts. It prints no key, no account id and no transaction id. A payout is looked up only to say whether an automatic one
exists yet: until it does, the net is an "expected payout (unverified)", never a verified payout.
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional

from . import stripe_sandbox_actual as sbx
from .accounting_contract import decimal_str
from .provider import IntegrationError
from .providers.stripe_payouts import StripePayoutsProvider
from .reconciliation import TYPE_SIGN

Out = Callable[[str], None]


def summarise(lines: List[Mapping[str, Any]]) -> Dict[str, Any]:
    """Totals in minor units from normalised balance-transaction lines."""
    t = {"charges": [], "card_fees": 0, "dispute_fee": 0, "refunds": [], "disputes": [], "other": [], "net": 0}
    for ln in lines:
        typ, amt = ln["type"], int(ln["amount"])
        if typ == "charge":
            t["charges"].append(amt)
        elif typ == "fee":
            if ln.get("reporting_category") == "dispute":
                t["dispute_fee"] += amt
            else:
                t["card_fees"] += amt
        elif typ == "refund":
            t["refunds"].append(amt)
        elif typ == "dispute":
            t["disputes"].append(amt)
        else:
            t["other"].append((typ, amt))
        t["net"] += TYPE_SIGN.get(typ, 0) * amt
    return t


def compare(t: Mapping[str, Any]) -> List[Dict[str, Any]]:
    exp_charges = sorted(p[2] for p in sbx.PAYMENTS)
    rows = [
        ("payments (count)", f"{len(sbx.PAYMENTS)}", f"{len(t['charges'])}"),
        ("payment amounts", exp_charges, sorted(t["charges"])),
        ("gross", sbx.GROSS, sum(t["charges"])),
        ("card fees", sbx.CARD_FEES, t["card_fees"]),
        ("dispute fee", sbx.DISPUTE_FEE, t["dispute_fee"]),
        ("refunds", [sbx.REFUND[2]], sorted(t["refunds"])),
        ("dispute withdrawals", [sbx.DISPUTE[2]], sorted(t["disputes"])),
        ("other transaction types (none expected)", [], t["other"]),
        ("net of all lines = expected payout (unverified)", sbx.EXPECTED_NET, t["net"]),
    ]
    return [{"item": n, "expected": e, "found": f, "match": e == f} for n, e, f in rows]


def _fmt(v: Any) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    if isinstance(v, tuple):
        return f"{v[0]} {_fmt(v[1])}"
    return decimal_str(int(v), sbx.CURRENCY) if isinstance(v, int) else str(v)


def run(env: Optional[Mapping[str, str]] = None, *, request: Optional[Callable] = None, out: Out = print) -> int:
    e = dict(os.environ if env is None else env)
    kw = {"request": request} if request is not None else {}
    try:
        stripe = StripePayoutsProvider(e.get("STRIPE_API_KEY", ""), api_version=e.get("STRIPE_API_VERSION") or None,
                                       allow_test_secret_key=str(e.get("STRIPE_ALLOW_TEST_SECRET_KEY", "")).strip() in ("1", "true", "yes"),
                                       **kw)
        payouts = stripe.search_objects("payout", {})              # the first call is the livemode=false proof when the opt-in is used
        lines = [o.normalized_fields for o in stripe.search_objects("balance_transaction", {"scope": "account"})]
    except IntegrationError as ex:
        out(f"REFUSED/FAILED: {ex.code.value}: {str(ex)[:200]}")
        return 2
    out("Stripe account check (read-only, GET only)")
    for w in stripe.warnings:
        out(f"  livemode=false proof passed. {w}")
    if not stripe.warnings:
        out("  restricted key in use (no opt-in needed).")
    t = summarise(lines)
    rows = compare(t)
    out(f"  {len(lines)} lines from the account's balance transactions")
    for r in rows:
        out(f"  {'OK ' if r['match'] else 'DIFF'} {r['item']:<48} expected {_fmt(r['expected'])} | found {_fmt(r['found'])}")
    auto = [p.normalized_fields for p in payouts if p.normalized_fields.get("automatic")]
    out(f"  payouts: {len(payouts)} found, {len(auto)} automatic. "
        + ("An automatic payout exists: verify it with the demo (--mode live --payout-id ...)." if auto else
           f"None yet (funds mature {sbx.FUNDS_MATURE}): the net stays an {sbx.PAYOUT_LABEL_UNVERIFIED}."))
    ok = all(r["match"] for r in rows)
    out("  RESULT: the account matches the seeded scenario." if ok else "  RESULT: DIFFERENCES found; see DIFF rows.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
