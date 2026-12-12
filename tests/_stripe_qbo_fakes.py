"""Offline fakes for the Stripe payout and QuickBooks Online providers.

Everything here is a FIXTURE-grade simulation written from the public API documentation: it is not captured from a
live account and proves nothing about live behaviour. Its value is that it enforces the protocol rules the providers
must honour — in particular that Intuit's refresh token ROTATES (the old one stops working), that ``requestid`` replays
the original answer, that a duplicate DocNumber is refused, and that Stripe's payout filter is GET-only.
"""
from __future__ import annotations

import base64
import copy
import json
import re
import urllib.parse
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple


FIX = Path(__file__).resolve().parent / "fixtures" / "stripe_qbo"


def load(kind: str, name: str) -> Any:
    return json.loads((FIX / kind / name).read_text(), parse_float=Decimal)


# ── Stripe ───────────────────────────────────────────────────────────────────────────────────────────────
class FakeStripe:
    """GET-only Stripe. Records every call; any non-GET fails the test. Serves payouts and a payout's balance
    transactions with cursor pagination (``page_size`` overrides the requested limit to force multiple pages)."""

    def __init__(self, *, payouts: Mapping[str, dict], txns_by_payout: Mapping[str, List[dict]], key: str,
                 page_size: Optional[int] = None, status_script: Optional[List[int]] = None):
        self.payouts, self.txns, self.key, self.page_size = dict(payouts), dict(txns_by_payout), key, page_size
        self.calls: List[Tuple[str, str, Dict[str, str]]] = []
        self.status_script = list(status_script or [])

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
        self.calls.append((method, url, dict(headers)))
        assert method == "GET", f"stripe provider sent {method}"
        assert body is None
        if self.status_script:
            st = self.status_script.pop(0)
            if st != 200:
                return st, {"error": {"type": "api_error", "message": "scripted"}}
        if headers.get("Authorization") != f"Bearer {self.key}":
            return 401, {"error": {"type": "invalid_request_error", "message": "Invalid API Key"}}
        parsed = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        path = parsed.path
        m = re.fullmatch(r"/v1/payouts/([^/]+)", path)
        if m:
            p = self.payouts.get(urllib.parse.unquote(m.group(1)))
            return (200, copy.deepcopy(p)) if p else (404, {"error": {"type": "invalid_request_error", "message": "No such payout"}})
        if path == "/v1/payouts":
            data = list(self.payouts.values())
            return 200, {"object": "list", "data": data[: int(q.get("limit", 10))], "has_more": False}
        m = re.fullmatch(r"/v1/balance_transactions/([^/]+)", path)
        if m:
            for rows in self.txns.values():
                for t in rows:
                    if t["id"] == m.group(1):
                        return 200, copy.deepcopy(t)
            return 404, {"error": {"type": "invalid_request_error", "message": "No such balance transaction"}}
        if path == "/v1/balance_transactions":
            rows = self.txns.get(q.get("payout", ""), [])
            limit = self.page_size or int(q.get("limit", 10))
            start = 0
            if "starting_after" in q:
                start = [t["id"] for t in rows].index(q["starting_after"]) + 1
            page = rows[start:start + limit]
            return 200, {"object": "list", "data": copy.deepcopy(page), "has_more": start + limit < len(rows)}
        return 404, {}


def fixture_stripe(key: str = "rk_test_FIXTURE_KEY_0001-DO-NOT-STORE") -> FakeStripe:
    page1, page2 = load("stripe", "balance_transactions_page1.fixture.json"), load("stripe", "balance_transactions_page2.fixture.json")
    return FakeStripe(payouts={"po_FX0001": load("stripe", "payout_automatic.fixture.json"),
                               "po_FX0002": load("stripe", "payout_manual.fixture.json")},
                      txns_by_payout={"po_FX0001": page1["data"] + page2["data"]}, key=key, page_size=3)


def _txn(i: str, typ: str, amount: int, fee: int, src: str, cat: str, desc: str) -> dict:
    return {"id": i, "object": "balance_transaction", "amount": amount, "currency": "usd", "description": desc, "fee": fee,
            "fee_details": [{"amount": fee, "description": "Stripe processing fees", "type": "stripe_fee"}] if fee else [],
            "net": amount - fee, "reporting_category": cat, "source": src, "status": "available", "type": typ}


def deck_shaped_payout() -> Tuple[dict, List[dict]]:
    """A payout built from Stripe's documented US pricing (2.9% + 30c per charge; refunds do not return the fee; a
    $15.00 dispute-received fee) whose lines are gross 10,000.00 / fees 329.30 / refund 250.00 / dispute 180.00 /
    net 9,240.70. 81 domestic card charges, every amount a multiple of $10 so 2.9% is exact. This shows the figure set
    is ARITHMETICALLY CONSISTENT with those rules; it does not show that Stripe test mode would produce it."""
    amounts = [12000] * 73 + [11000] * 6 + [18000, 40000]
    assert len(amounts) == 81 and sum(amounts) == 1_000_000
    txns = []
    for n, a in enumerate(amounts, 1):
        txns.append(_txn(f"txn_DK{n:04d}", "charge", a, round(a * 0.029) + 30, f"ch_DK{n:04d}", "charge", f"charge {n}"))
    txns.append(_txn("txn_DKREF", "refund", -25000, 0, "re_DK0001", "refund", "partial refund of the $400.00 charge"))
    txns.append(_txn("txn_DKDISP", "adjustment", -18000, 1500, "du_DK0001", "dispute", "Chargeback withdrawal for the $180.00 charge"))
    net = sum(t["net"] for t in txns)
    payout = {"id": "po_DECK01", "object": "payout", "amount": net, "currency": "usd", "automatic": True, "status": "paid",
              "livemode": False, "arrival_date": 1767312000, "created": 1767139200, "method": "standard", "type": "bank_account"}
    return payout, txns
