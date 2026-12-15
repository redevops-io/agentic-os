"""A SYNTHETIC stand-in for one shop's Admin GraphQL endpoint, behind the provider's ``request`` seam.

Written from Shopify's Admin GraphQL 2026-10 reference pages. NOT captured from a live store and it proves nothing about Shopify's
behaviour (no payout can be produced on a development store, so there is nothing real to capture). It enforces the protocol rules the
provider must honour: POST over https to the shop's own host, the token in ``X-Shopify-Access-Token``, a body holding one read-only
``query``, cost-based throttling, cursor pagination and the documented error codes. Every request is recorded.
"""
from __future__ import annotations

import copy
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

FIX = Path(__file__).resolve().parent / "fixtures" / "shopify"
SHOP = "synthetic-test-shop.myshopify.com"
TOKEN = "shpat_SYNTHETIC_ACCESS_TOKEN_0001"
PAYOUT = "spo_910000001"
PAYOUT_GID = "gid://shopify/ShopifyPaymentsPayout/910000001"


def load(name: str) -> Any:
    return json.loads((FIX / f"{name}.fixture.json").read_text(), parse_float=Decimal)


def all_balance_nodes() -> List[dict]:
    return [e["node"] for n in ("balance_transactions_page1", "balance_transactions_page2")
            for e in load(n)["data"]["shopifyPaymentsAccount"]["balanceTransactions"]["edges"]]


def txn(n: int, typ: str, amount: str, fee: str, net: str, *, payout: str = PAYOUT_GID, cur: str = "USD", order: Optional[str] = None,
        test: bool = False) -> dict:
    def m(a):
        return {"amount": a, "currencyCode": cur}
    return {"id": f"gid://shopify/ShopifyPaymentsBalanceTransaction/{n}", "type": typ, "amount": m(amount), "fee": m(fee), "net": m(net),
            "transactionDate": "2026-11-20T10:00:00Z", "test": test, "sourceId": str(n + 7000), "sourceOrderTransactionId": None,
            "sourceType": "CHARGE", "adjustmentReason": None,
            "associatedOrder": {"id": f"gid://shopify/Order/{n}", "name": order} if order else None,
            "associatedPayout": {"id": payout, "status": "PAID"}}


class FakeShopify:
    """Callable ``(method, url, headers, body) -> (status, json)``."""

    def __init__(self, *, payouts: Optional[Mapping[str, dict]] = None, txns_by_payout: Optional[Mapping[str, List[dict]]] = None,
                 token: str = TOKEN, shop: str = SHOP, page_size: Optional[int] = None, script: Optional[List[Any]] = None,
                 account: bool = True, available: float = 1996.0):
        pay, wd = load("payout_deposit_paid")["data"]["node"], load("payout_withdrawal")["data"]["node"]
        self.payouts = dict(payouts if payouts is not None else {pay["id"]: pay, wd["id"]: wd})
        self.txns = dict(txns_by_payout if txns_by_payout is not None else {PAYOUT_GID: all_balance_nodes()})
        self.token, self.shop, self.page_size, self.script = token, shop, page_size, list(script or [])
        self.account, self.available = account, available
        self.calls: List[dict] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Tuple[int, Any]:
        doc = json.loads(body.decode("utf-8")) if body else {}
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body.decode("utf-8") if body else "", "doc": doc})
        assert method == "POST", f"shopify provider sent {method}"
        assert url == f"https://{self.shop}/admin/api/2026-10/graphql.json", f"unexpected url {url}"
        q = doc.get("query", "")
        assert re.match(r"\s*query\b", q) and not re.search(r"\b(mutation|subscription)\b", q), "not a read-only query"
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            if step is not None:
                return (step, {}) if isinstance(step, int) else (200, step)
        if headers.get("X-Shopify-Access-Token") != self.token:
            return 401, {"errors": f"[API] Invalid API key or access token (echo: {headers.get('X-Shopify-Access-Token')})"}
        return 200, self._answer(doc)

    def _ext(self) -> dict:
        return {"cost": {"requestedQueryCost": 100, "actualQueryCost": 40, "throttleStatus": {
            "maximumAvailable": 2000.0, "currentlyAvailable": self.available, "restoreRate": 100.0}}}

    def _answer(self, doc: Mapping[str, Any]) -> dict:
        q, v = doc["query"], doc.get("variables") or {}
        name = re.match(r"\s*query\s+(\w+)", q).group(1)
        acct = {"id": "gid://shopify/ShopifyPaymentsAccount/1"} if self.account else None
        if name == "ShopifyConnect":
            out = copy.deepcopy(load("connect"))
            if not self.account:
                out["data"]["shopifyPaymentsAccount"] = None
            return {"data": out["data"], "extensions": self._ext()}
        if name == "ShopifyPayout":
            return {"data": {"node": copy.deepcopy(self.payouts.get(v["id"]))}, "extensions": self._ext()}
        if name == "ShopifyBalanceTransaction":
            for rows in self.txns.values():
                for t in rows:
                    if t["id"] == v["id"]:
                        return {"data": {"node": copy.deepcopy(t)}, "extensions": self._ext()}
            return {"data": {"node": None}, "extensions": self._ext()}
        if name in ("ShopifyPayouts", "ShopifyBalanceTransactions", "ShopifyDisputes"):
            if acct is None:
                return {"data": {"shopifyPaymentsAccount": None}, "extensions": self._ext()}
            if name == "ShopifyPayouts":
                rows, field = list(self.payouts.values()), "payouts"
            elif name == "ShopifyDisputes":
                rows, field = list(load("disputes")["data"]["shopifyPaymentsAccount"]["disputes"]["edges"]), "disputes"
                rows = [e["node"] for e in rows]
            else:
                m = re.fullmatch(r"payments_transfer_id:(\d+)", v.get("query") or "")
                assert m, f"unexpected balance transaction filter {v.get('query')!r}"
                rows, field = list(self.txns.get(f"gid://shopify/ShopifyPaymentsPayout/{m.group(1)}", [])), "balanceTransactions"
            size = min(int(v["first"]), self.page_size or 10 ** 6)
            start = int(v["after"][1:]) + 1 if v.get("after") else 0
            page = rows[start:start + size]
            edges = [{"cursor": f"c{start + i}", "node": copy.deepcopy(n)} for i, n in enumerate(page)]
            conn = {"edges": edges, "pageInfo": {"hasNextPage": start + size < len(rows), "endCursor": edges[-1]["cursor"] if edges else None}}
            return {"data": {"shopifyPaymentsAccount": {**acct, field: conn}}, "extensions": self._ext()}
        raise AssertionError(f"fake has no operation {name}")

    def operations(self) -> List[str]:
        return [re.match(r"\s*query\s+(\w+)", c["doc"]["query"]).group(1) for c in self.calls]
