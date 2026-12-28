"""A stateful fake of the parts of Stripe the refund path touches, served over HTTP on loopback (127.0.0.1, an ephemeral port).

The REAL connectors ``StripeAdapter`` talks to it through the REAL ``UrllibTransport``: :class:`LoopbackTransport` only rewrites the fixed
``https://api.stripe.com/`` prefix to the loopback address and refuses any other host, so no request can leave the machine. No real key:
the resolver hands out an obviously fake ``sk_test_`` string.

Modelled because a kind fake would let a broken kernel pass: a refund POST without an amount refunds the WHOLE remaining balance; an
Idempotency-Key replays the stored answer for the same body and answers 400 ``idempotency_error`` for another body; the remaining balance
is enforced; refunds are listable per charge with ``has_more``; scripted faults: the connection dropped BEFORE the refund is applied, or
AFTER it was applied (the answer is lost), a refund list that lags (``hidden``), refunds created ``pending`` and settled later. A replayed
answer carries ``Idempotent-Replayed: true``. ``POST /v1/payment_intents`` with ``confirm=true`` and the test card ``pm_card_visa``
creates a succeeded payment intent and its charge; like Stripe since 2026-09-30, a create naming ``payment_method_types`` in any form
is refused (``payment_method_types_no_longer_supported``), and a confirmed create needs
``automatic_payment_methods[allow_redirects]=never`` or a ``return_url``. ``leak_auth_in_errors`` makes every error message repeat the request's Authorization
header, the worst case a redaction check has to catch.
"""
from __future__ import annotations

import copy
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

STRIPE_PREFIX = "https://api.stripe.com/"
#: Stripe's answer to a PaymentIntent create that names payment_method_types (API 2026-09-30 onwards)
PAYMENT_METHOD_TYPES_REMOVED = ("The `payment_method_types` parameter is no longer supported. Payment methods are now managed from your "
                                "Dashboard settings.")


def charge(cid: str = "ch_TEST123", **over: Any) -> Dict[str, Any]:
    base = {"id": cid, "object": "charge", "amount": 1099, "amount_captured": 1099, "amount_refunded": 0, "captured": True,
            "currency": "usd", "disputed": False, "dispute": None, "paid": True, "payment_intent": "pi_TEST789",
            "refunded": False, "status": "succeeded", "livemode": False}
    base.update(over)
    return base


class FakeStripeState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.charges: Dict[str, Dict[str, Any]] = {"ch_TEST123": charge(), "ch_OTHER456": charge("ch_OTHER456", payment_intent="pi_OTHER456")}
        self.payment_intents: Dict[str, Dict[str, Any]] = {
            "pi_TEST789": {"id": "pi_TEST789", "object": "payment_intent", "status": "succeeded", "latest_charge": "ch_TEST123"}}
        self.refunds: List[Dict[str, Any]] = []
        self.idem: Dict[str, tuple] = {}
        self.requests: List[Dict[str, Any]] = []
        self.script: List[str] = []                  # per refund POST: "drop_before" | "drop_after"
        self.default_refund_status = "succeeded"
        self.hidden: set = set()
        self.on_post = None                          # hook(path) run before a POST is handled, outside the lock (a slow provider)
        self.leak_auth_in_errors = False
        self.forced: Dict[str, tuple] = {}            # "METHOD /path" -> (status, json[, headers]): answered instead, once
        self._n = 0
        self._pi = 0

    def posts(self) -> List[Dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "POST"]

    def settle(self, status: str = "succeeded") -> None:
        with self.lock:
            for r in self.refunds:
                if r["status"] in ("pending", "requires_action"):
                    r["status"] = status

    def forget_keys(self) -> None:
        self.idem.clear()

    def _apply(self, form: Dict[str, str]) -> Dict[str, Any]:
        ch = self.charges[form["charge"]]
        remaining = ch["amount_captured"] - ch["amount_refunded"]
        amount = int(form["amount"]) if "amount" in form else remaining
        self._n += 1
        md = {k[len("metadata["):-1]: v for k, v in form.items() if k.startswith("metadata[")}
        r = {"id": f"re_LOOP{self._n:04d}", "object": "refund", "amount": amount, "charge": ch["id"], "currency": ch["currency"],
             "payment_intent": ch.get("payment_intent"), "status": self.default_refund_status, "metadata": md, "reason": form.get("reason")}
        self.refunds.append(r)
        ch["amount_refunded"] += amount
        ch["refunded"] = ch["amount_refunded"] >= ch["amount_captured"]
        return r

    @staticmethod
    def _err(status: int, etype: str, msg: str, *, code: str = "", param: str = "") -> tuple:
        err = {"type": etype, "message": msg}
        err.update({k: v for k, v in (("code", code), ("param", param)) if v})
        return status, {"error": err}

    def _payment_intent(self, form: Dict[str, str]) -> tuple:
        if any(k == "payment_method_types" or k.startswith("payment_method_types[") for k in form):
            return self._err(400, "invalid_request_error", PAYMENT_METHOD_TYPES_REMOVED,
                             code="payment_method_types_no_longer_supported", param="payment_method_types")
        if form.get("confirm") == "true" and form.get("automatic_payment_methods[allow_redirects]") != "never" and not form.get("return_url"):
            return self._err(400, "invalid_request_error", "A return_url must be specified because this Payment Intent is configured to "
                             "automatically accept the payment methods enabled in the Dashboard, some of which may require a full page "
                             "redirect to succeed.", param="return_url")
        if form.get("payment_method") != "pm_card_visa" or form.get("confirm") != "true":
            return self._err(400, "invalid_request_error", "only a confirmed pm_card_visa payment is modelled")
        amount, currency = int(form.get("amount", "0")), form.get("currency", "")
        if amount <= 0 or not currency:
            return self._err(400, "invalid_request_error", "amount and currency are required")
        self._pi += 1
        pid, cid = f"pi_GATE{self._pi:04d}", f"ch_GATE{self._pi:04d}"
        self.charges[cid] = charge(cid, amount=amount, amount_captured=amount, currency=currency, payment_intent=pid)
        md = {k[len("metadata["):-1]: v for k, v in form.items() if k.startswith("metadata[")}
        self.payment_intents[pid] = {"id": pid, "object": "payment_intent", "status": "succeeded", "latest_charge": cid,
                                     "amount": amount, "currency": currency, "livemode": False, "metadata": md}
        return 200, copy.deepcopy(self.payment_intents[pid])

    def handle(self, method: str, path: str, query: Dict[str, str], headers: Dict[str, str], form: Dict[str, str]) -> Optional[tuple]:
        """``(status, json)``, ``(status, json, headers)``, or ``None`` to drop the connection without an answer."""
        out = self._handle(method, path, query, headers, form)
        if out is not None and self.leak_auth_in_errors and out[0] >= 400 and isinstance(out[1].get("error"), dict):
            err = dict(out[1]["error"], message=f"{out[1]['error'].get('message', '')} (sent: {headers.get('Authorization', '')})")
            out = (out[0], {"error": err}, *out[2:])
        return out

    def _handle(self, method: str, path: str, query: Dict[str, str], headers: Dict[str, str], form: Dict[str, str]) -> Optional[tuple]:
        with self.lock:
            self.requests.append({"method": method, "path": path, "query": dict(query), "headers": dict(headers), "form": dict(form)})
            if f"{method} {path}" in self.forced:
                return self.forced.pop(f"{method} {path}")
            if not headers.get("Authorization", "").startswith(("Bearer sk_test_", "Bearer rk_test_")):
                return self._err(401, "invalid_request_error", "no key")
            if method == "GET":
                if path.startswith("/v1/charges/"):
                    c = self.charges.get(path.rsplit("/", 1)[1])
                    return (200, copy.deepcopy(c)) if c else self._err(404, "invalid_request_error", "No such charge")
                if path.startswith("/v1/payment_intents/"):
                    p = self.payment_intents.get(path.rsplit("/", 1)[1])
                    return (200, copy.deepcopy(p)) if p else self._err(404, "invalid_request_error", "No such payment_intent")
                if path == "/v1/refunds":
                    rows = [r for r in reversed(self.refunds) if r["id"] not in self.hidden]
                    if "charge" in query:
                        rows = [r for r in rows if r["charge"] == query["charge"]]
                    if "payment_intent" in query:
                        rows = [r for r in rows if r.get("payment_intent") == query["payment_intent"]]
                    if "starting_after" in query:
                        ids = [r["id"] for r in rows]
                        rows = rows[ids.index(query["starting_after"]) + 1:] if query["starting_after"] in ids else []
                    limit = int(query.get("limit", 10))
                    return 200, {"object": "list", "has_more": len(rows) > limit, "data": copy.deepcopy(rows[:limit])}
                if path.startswith("/v1/refunds/"):
                    r = next((x for x in self.refunds if x["id"] == path.rsplit("/", 1)[1]), None)
                    return (200, copy.deepcopy(r)) if r else self._err(404, "invalid_request_error", "No such refund")
                if path == "/v1/balance":
                    return 200, {"object": "balance", "livemode": False}
                return self._err(404, "invalid_request_error", "unrecognized request URL")
            if method == "POST" and path == "/v1/payment_intents":
                return self._payment_intent(form)
            if method == "POST" and path == "/v1/refunds":
                fault = self.script.pop(0) if self.script else ""
                if fault == "drop_before":
                    return None
                key = headers.get("Idempotency-Key", "")
                replayed = False
                if key and key in self.idem:
                    stored_form, stored = self.idem[key]
                    replayed = stored_form == form
                    resp = stored if replayed else self._err(400, "idempotency_error", "Keys for idempotent requests can only be used with the same parameters")
                else:
                    ch = self.charges.get(form.get("charge", ""))
                    if ch is None:
                        resp = self._err(404, "invalid_request_error", "No such charge")
                    elif ch["amount_captured"] - ch["amount_refunded"] <= 0:
                        resp = self._err(400, "invalid_request_error", "Charge has already been refunded.")
                    elif "amount" in form and int(form["amount"]) > ch["amount_captured"] - ch["amount_refunded"]:
                        resp = self._err(400, "invalid_request_error", "Refund amount exceeds charge amount.")
                    else:
                        resp = (200, copy.deepcopy(self._apply(form)))
                    if key:
                        self.idem[key] = (dict(form), resp)
                if fault == "drop_after":
                    return None
                return (resp[0], copy.deepcopy(resp[1])) + (({"Idempotent-Replayed": "true"},) if replayed else ())
            return self._err(404, "invalid_request_error", "unrecognized request URL")


class _Handler(BaseHTTPRequestHandler):
    state: FakeStripeState

    def log_message(self, *a: Any) -> None:  # quiet
        pass

    def _serve(self, method: str) -> None:
        parts = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        form = dict(urllib.parse.parse_qsl(body, keep_blank_values=True))
        hook = self.server.state.on_post  # type: ignore[attr-defined]
        if method == "POST" and hook is not None:
            hook(parts.path)
        out = self.server.state.handle(method, parts.path, dict(urllib.parse.parse_qsl(parts.query)), dict(self.headers), form)  # type: ignore[attr-defined]
        if out is None:
            self.close_connection = True                      # no answer at all: the client sees the connection end
            return
        status, payload = out[0], out[1]
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for name, value in (out[2] if len(out) > 2 else {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")


class LoopbackStripe:
    """Context manager: a fake Stripe on 127.0.0.1:<ephemeral>."""

    def __init__(self) -> None:
        self.state = FakeStripeState()
        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._srv.state = self.state  # type: ignore[attr-defined]
        self.port = self._srv.server_address[1]
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> "LoopbackStripe":
        self._t.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class LoopbackTransport:
    """The real ``UrllibTransport``, with the fixed Stripe prefix rewritten to loopback. Any other URL is refused (nothing leaves the host)."""

    def __init__(self, port: int, timeout: float = 5.0) -> None:
        from redevops_connectors import UrllibTransport  # noqa: PLC0415
        self._inner = UrllibTransport()
        self._base = f"http://127.0.0.1:{port}/"
        self._timeout = timeout

    def request(self, method, url, *, headers=None, body=None, timeout=30.0):
        if not url.startswith(STRIPE_PREFIX):
            raise AssertionError(f"refusing a non-Stripe URL in a loopback test: {url}")
        return self._inner.request(method, self._base + url[len(STRIPE_PREFIX):], headers=headers, body=body,
                                   timeout=min(timeout, self._timeout))


def fake_resolver():
    from redevops_connectors.credentials import InMemorySecretResolver  # noqa: PLC0415
    r = InMemorySecretResolver()
    r.put("stripe:token", {"api_key": "sk_test_LOOPBACK_FAKE_0000"})
    return r
