r"""The ``stripe_test_mode_same_key_replay`` acceptance gate (``OPEN_MONEY_SAFETY_GATES`` in agentic_os/integrations/financial.py).

The kernel's reconcile path assumes that Stripe replays a refund POST sent again with the same Idempotency-Key and the same body, and never
makes a second refund. This gate checks that against Stripe in TEST MODE, through the kernel's :class:`FinancialActions` and the hardened
connectors ``StripeAdapter``. It creates, in the test-mode account of the key it is given, ONE PaymentIntent confirmed with Stripe's test
card ``pm_card_visa`` and refunds of that payment only. It deletes or cancels nothing.

What it asserts:

* **A1** the same key and the same body POSTed twice: Stripe answers the second POST with the same refund id, and the charge has exactly
  one refund;
* **A2** the same key with a different body: Stripe answers ``idempotency_error``, and the kernel maps an adapter call that meets it to
  UNKNOWN (HELD for reconciliation), never NOT_APPLIED. It also checks the case where the adapter finds the first refund in Stripe's list;
* **A3** the answer to a refund POST is dropped on the client after the POST reached Stripe: the kernel records UNKNOWN; a reconcile
  (probe, then a retry under the same key, with the refund held back from the list to model list lag) ends APPLIED with the same refund
  id, and exactly one refund carries that key;
* **A4** the charge's refund list matches the kernel's ledgers: every refund on the charge is an APPLIED ledger row (same id, key and
  amount), no ledger row claims a refund Stripe does not have, and the charge's refunded total is their sum.

The key is read from ``$STRIPE_TEST_API_KEY`` only. Only a value that is exactly a Stripe test-mode secret or restricted key
(``sk_test_`` or ``rk_test_`` followed by at least 16 ASCII letters or digits, and no ``_live_`` anywhere) is accepted; anything else
is refused before any request, and the value is never printed. A restricted key needs write access to PaymentIntents and Refunds and
read access to Charges. The key never appears in the output: every console line, error text and report field is redacted, and before
anything is written the gate scans its console output and both report files for the key's value and for any Stripe live- or test-key
pattern. If either is found it writes nothing and exits 3.

The report folder ``<out>/stripe_test_mode_<UTC timestamp>/`` (``report.json``, redacted, and a short ``summary.md``) is created and
checked BEFORE the first request: an ``--out`` that cannot be written, or a report folder that already exists, is refused with no
request sent.

Run procedure (two steps). uv resolves, fetches and builds packages (git, PEP 517 builds, build hooks), and every process it starts
would inherit the key; so the key is present only in step 2, which runs the prepared interpreter directly and builds nothing.

Step 1, with no key anywhere: a checkout of the fixed commit and its own environment, then the dry run::

    git worktree add <checkout> <commit>
    cd <checkout>
    uv sync --frozen --extra dev --extra connectors
    uv pip install --no-deps --python .venv/bin/python \
      "redevops-connectors @ git+https://github.com/redevops-io/redevops-connectors.git@5d1a4110960fe26d837bb24e736768e6cb7aaa94"
    git diff --quiet uv.lock
    .venv/bin/python -E -s -m tests.live.stripe_replay_gate --loopback --out <report-dir>      # must end PASS, exit 0

Step 2, the keyed run, from the same checkout; only PATH, HOME and the key reach the interpreter::

    vcred run STRIPE_TEST_API_KEY=<mount/path>#<KEY> -- sh -c 'exec env -i PATH=/usr/bin:/bin HOME="$HOME" STRIPE_TEST_API_KEY="$STRIPE_TEST_API_KEY" .venv/bin/python -E -s -m tests.live.stripe_replay_gate --out "<report-dir>"'

Every request sends the connectors' pinned Stripe-Version unless ``--stripe-version`` says otherwise: ``account-default`` sends none,
and a version string sends that one. For every non-2xx answer the request log keeps the Stripe error's type, code, param, decline
code, doc URL and message (redacted), the Stripe-Version sent, and the answer's Request-Id and Stripe-Version headers; a failed run
also prints them.

``--loopback`` runs the whole gate against the fake Stripe of tests/_loopback_stripe.py with a generated fake key and no network; it
never reads ``$STRIPE_TEST_API_KEY``. The opt-in pytest form is tests/live/test_stripe_test_mode_replay.py (never run it with ``-l`` /
``--showlocals``). Exit codes: 0 every assertion passed, 1 an assertion failed or the run broke, 2 refused before any request, 3 the
redaction check failed (nothing written).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, List, Mapping, Optional, TextIO

GATE = "stripe_test_mode_same_key_replay"
KEY_ENV = "STRIPE_TEST_API_KEY"
API = "https://api.stripe.com/v1/"
_TEST_KEY_PREFIXES = ("sk_" + "test_", "rk_" + "test_")
#: exactly a Stripe test-mode secret or restricted key, nothing around it
_TEST_KEY = re.compile(r"(?:sk|rk)_test_[A-Za-z0-9]{16,}")
#: any Stripe secret, restricted or publishable key text, test or live, masked or not
_KEY_TEXT = re.compile(r"(?<![A-Za-z0-9])(?:sk|rk|pk)_(?:test|live)_[^\s\"'\\,;)\]}]*")
_KEY_SCAN = re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)_(?:test|live)_")
REDACTED = "[REDACTED_KEY]"
PAYMENT_AMOUNT = 2000                                         # minor units (USD cents) of the one test payment
A1_AMOUNT, A3_AMOUNT = 300, 400
PLAN_DIGEST = "sha256:" + hashlib.sha256(GATE.encode()).hexdigest()


def redact(text: str, key: str) -> str:
    """``text`` with the key's value and anything that looks like a Stripe key replaced."""
    if key:
        text = text.replace(key, REDACTED)
    return _KEY_TEXT.sub(REDACTED, text)


def leaks(text: str, key: str) -> bool:
    """Does ``text`` contain the key's value or any Stripe live- or test-key pattern?"""
    return bool((key and key in text) or _KEY_SCAN.search(text))


def key_is_test_mode(value: str) -> bool:
    """Is ``value`` exactly a Stripe test-mode secret or restricted key? No padding, no other characters, no live key material."""
    return type(value) is str and "_live_" not in value and _TEST_KEY.fullmatch(value) is not None


class Console:
    """Every line the gate prints: redacted, then checked again; a line that still leaks is withheld (and fails the run)."""

    def __init__(self, key: str, out: Optional[TextIO] = None) -> None:
        self._key, self._out = key, out
        self.lines: List[str] = []
        self.withheld = 0

    def __call__(self, line: str) -> None:
        line = redact(str(line), self._key)
        if leaks(line, self._key):
            self.withheld += 1
            line = "[line withheld by the redaction check]"
        self.lines.append(line)
        print(line, file=self._out or sys.stdout, flush=True)


def _md_key(row: Any) -> str:
    md = row.get("metadata") if isinstance(row, dict) else None
    return str(md.get("agentic_idempotency_key", "")) if isinstance(md, dict) else ""


def _error_type(data: Any) -> str:
    err = data.get("error") if isinstance(data, dict) else None
    return str(err.get("type") or "") if isinstance(err, dict) else ""


#: the fields of a Stripe error object the report keeps (each redacted)
ERROR_FIELDS = ("type", "code", "param", "decline_code", "doc_url", "message")
#: ``--stripe-version`` values: the connectors pin (the default; no change to any request), or no Stripe-Version header at all
VERSION_PIN, VERSION_ACCOUNT_DEFAULT = "pin", "account-default"
_VERSION = re.compile(r"\d{4}-\d{2}-\d{2}(?:\.[a-z]+)?")


def _error_details(data: Any, key: str) -> Dict[str, str]:
    """The Stripe error object's fields, redacted; ``{}`` when the answer carries none."""
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return {}
    return {f: redact(str(err.get(f)), key)[:500] for f in ERROR_FIELDS if err.get(f) not in (None, "")}


def _header(headers: Mapping[str, Any], name: str) -> str:
    low = name.lower()
    return next((str(v) for k, v in (headers or {}).items() if str(k).lower() == low), "")


class GateTransport:
    """Wraps the real transport. Keeps a redacted request log for the report, can drop the answer of the next refund POST after it
    reached Stripe (``drop_next_refund_post``), and can hold refunds carrying given keys back from refund LISTS (``hide_keys``, list
    lag) until the next refund POST with that key. The last refund POST's headers and body are kept in memory for the replay; they are
    never logged or reported."""

    def __init__(self, inner: Any, key: str, stripe_version: str = VERSION_PIN) -> None:
        self._inner, self._key, self._version = inner, key, stripe_version
        self.log: List[Dict[str, Any]] = []
        self.drop_next_refund_post = False
        self.hide_keys: set = set()
        self.last_refund_post: Optional[tuple] = None

    def request(self, method, url, *, headers=None, body=None, timeout=30.0):
        from redevops_connectors.transport import Response, TransportTimeout  # noqa: PLC0415
        rel = url[len(API):] if url.startswith(API) else "<not the Stripe API>"
        path, _, query = rel.partition("?")
        hdrs = dict(headers or {})
        if self._version != VERSION_PIN:                     # --stripe-version: the same for the gate's own calls and the adapter's
            hdrs = {k: v for k, v in hdrs.items() if str(k).lower() != "stripe-version"}
            if self._version != VERSION_ACCOUNT_DEFAULT:
                hdrs["Stripe-Version"] = self._version
            headers = hdrs
        entry: Dict[str, Any] = {"n": len(self.log) + 1, "method": method, "path": "/v1/" + path,
                                 "query": redact(query, self._key), "idempotency": redact(hdrs.get("Idempotency-Key", ""), self._key),
                                 "stripe_version_sent": redact(_header(hdrs, "Stripe-Version"), self._key) or "(none: account default)"}
        if method == "POST" and path == "refunds":
            self.last_refund_post = (hdrs, body)
        started = time.monotonic()
        try:
            resp = self._inner.request(method, url, headers=headers, body=body, timeout=timeout)
        except TransportTimeout:
            entry.update(status=0, result="timeout")
            self.log.append(entry)
            raise
        except Exception as e:
            entry.update(status=0, result=f"transport_error:{type(e).__name__}")
            self.log.append(entry)
            raise
        rh = {str(k).lower(): v for k, v in (getattr(resp, "headers", None) or {}).items()}
        entry.update(status=resp.status, ms=round((time.monotonic() - started) * 1000), replayed=rh.get("idempotent-replayed") == "true",
                     stripe_error=_error_type(resp.json))
        if not 200 <= int(resp.status or 0) < 300:
            entry["error_details"] = _error_details(resp.json, self._key)
            if not entry["error_details"] and resp.text:
                entry["error_details"] = {"body": redact(str(resp.text), self._key)[:300]}
            entry["response_request_id"] = redact(rh.get("request-id", ""), self._key)
            entry["response_stripe_version"] = redact(rh.get("stripe-version", ""), self._key)
        if method == "POST" and path == "refunds":
            sent_key = hdrs.get("Idempotency-Key", "")
            if sent_key in self.hide_keys:
                self.hide_keys.discard(sent_key)
                entry["list_lag_ended"] = True
            if self.drop_next_refund_post:
                self.drop_next_refund_post = False
                entry["answer_dropped_by_gate"] = True
                self.log.append(entry)
                raise TransportTimeout("the gate dropped the answer after the refund POST reached the provider")
        if method == "GET" and path == "refunds" and self.hide_keys and isinstance(resp.json, dict) and isinstance(resp.json.get("data"), list):
            kept = [r for r in resp.json["data"] if _md_key(r) not in self.hide_keys]
            if len(kept) != len(resp.json["data"]):
                entry["held_back_from_list"] = len(resp.json["data"]) - len(kept)
                j = dict(resp.json, data=kept)
                resp = Response(status=resp.status, text=json.dumps(j), json=j, headers=getattr(resp, "headers", {}) or {})
        self.log.append(entry)
        return resp


class _Gate:
    def __init__(self, key: str, tp: GateTransport, say: Callable[[str], None], workdir: str, settle_s: float) -> None:
        self.key, self.tp, self.say, self.workdir, self.settle_s = key, tp, say, workdir, settle_s
        self.assertions: List[Dict[str, Any]] = []
        self.ledgers: Dict[str, str] = {}
        self.receipts: List[Dict[str, Any]] = []
        self.objects: Dict[str, Any] = {"payment_intent": "", "charge": "", "refunds": []}
        from redevops_connectors.credentials import InMemorySecretResolver  # noqa: PLC0415
        self.resolver = InMemorySecretResolver()
        self.resolver.put("stripe:token", {"api_key": key})
        from tests._fake_hardened_refund import Approvals  # noqa: PLC0415
        self.approvals = Approvals()

    # -- raw Stripe calls (the gate's own objects only) --
    def _headers(self, idem: str = "") -> Dict[str, str]:
        try:
            from redevops_connectors.providers.stripe import _version_header  # noqa: PLC0415
            version = _version_header()
        except ImportError:
            version = {}
        h = {"Authorization": f"Bearer {self.key}", **version}
        if idem:
            h["Idempotency-Key"] = idem
        return h

    def post(self, path: str, params: Mapping[str, Any], idem: str = ""):
        h = dict(self._headers(idem), **{"Content-Type": "application/x-www-form-urlencoded"})
        return self.tp.request("POST", API + path, headers=h, body=urllib.parse.urlencode(params).encode())

    def get(self, path: str, params: Optional[Mapping[str, Any]] = None):
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        return self.tp.request("GET", API + path + q, headers=self._headers())

    def refunds_on(self, charge: str) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        after = ""
        for _ in range(20):
            params = {"charge": charge, "limit": 100, **({"starting_after": after} if after else {})}
            r = self.get("refunds", params)
            if r.status != 200 or not isinstance(r.json, dict):
                raise RuntimeError(f"the refund list could not be read (HTTP {r.status})")
            page = [x for x in r.json.get("data") or [] if isinstance(x, dict)]
            rows.extend(page)
            if not r.json.get("has_more") or not page:
                return rows
            after = str(page[-1].get("id", ""))
        raise RuntimeError("the refund list has more than 20 pages")

    def refunds_until(self, charge: str, ok: Callable[[List[Dict[str, Any]]], bool], tries: int = 8) -> List[Dict[str, Any]]:
        rows = self.refunds_on(charge)
        for _ in range(tries):
            if ok(rows):
                return rows
            time.sleep(self.settle_s)
            rows = self.refunds_on(charge)
        return rows

    # -- the kernel --
    def kernel(self, name: str):
        from redevops_connectors.providers import StripeAdapter  # noqa: PLC0415
        from agentic_os.integrations import financial as F  # noqa: PLC0415
        from tests._fake_hardened_refund import authority  # noqa: PLC0415
        os.mkdir(os.path.join(self.workdir, name), 0o700)
        path = F.initialise_refund_state(path=os.path.join(self.workdir, name, "state", "refund_pins.sqlite3"))
        self.ledgers[name] = path
        ad = StripeAdapter(transport=self.tp, resolver=self.resolver, credential_ref="stripe:token",
                           pin_store=F.shared_refund_pin_store(path=path))
        return F.FinancialActions(ad, ledger=F.shared_action_ledger(path=path), approvals=self.approvals.verifier(),
                                  authority=authority(), retry_min_age_s=0.0)

    def request(self, mission: str, amount: int, charge: str):
        from agentic_os.integrations.financial import build_refund_request  # noqa: PLC0415
        req = build_refund_request(mission_id=mission, action_id="refund-1", currency="usd", plan_digest=PLAN_DIGEST,
                                   approval_ref=f"approval-{mission}-refund-1", amount=amount, charge=charge)
        self.approvals.for_request(req)
        return req

    def settled(self, fa, rc):
        """An APPLIED refund still PENDING at Stripe is observed until it settles (test-mode card refunds normally succeed at once)."""
        from agentic_os.integrations.financial import FinancialOutcome  # noqa: PLC0415
        from tests._fake_hardened_refund import SUPERVISOR  # noqa: PLC0415
        for _ in range(10):
            if rc.outcome is not FinancialOutcome.PENDING:
                return rc
            time.sleep(max(self.settle_s, 0.5))
            rc = fa.observe(rc, trigger=SUPERVISOR)
        return rc

    def note(self, step: str, rc) -> Dict[str, Any]:
        from agentic_os.integrations.financial import mission_disposition  # noqa: PLC0415
        d = {"step": step, "outcome": rc.outcome.value, "reason": redact(str(rc.reason), self.key),
             "provider_object_id": rc.provider_object_id, "verification": getattr(rc.verification, "value", str(rc.verification)),
             "idempotency": rc.idempotency_key, "action_receipt_status": rc.to_action_receipt().status,
             "disposition": mission_disposition(rc).get("event"), "error": redact(str(rc.error), self.key)[:300]}
        self.receipts.append(d)
        self.say(f"  {step}: {d['outcome']} ({d['reason']}) {d['provider_object_id']}")
        return d

    def check(self, aid: str, title: str, passed: bool, **evidence: Any) -> None:
        self.assertions.append({"id": aid, "title": title, "passed": bool(passed), "evidence": evidence})
        self.say(f"{'PASS' if passed else 'FAIL'} {aid}: {title}")

    # -- the run --
    def run(self, run_id: str) -> None:
        from agentic_os.integrations.financial import FinancialOutcome  # noqa: PLC0415
        from tests._fake_hardened_refund import ENV, SUPERVISOR  # noqa: PLC0415

        self.say("creating one test-mode PaymentIntent confirmed with pm_card_visa")
        pi = self.post("payment_intents", {"amount": PAYMENT_AMOUNT, "currency": "usd", "payment_method": "pm_card_visa", "confirm": "true",
                                           # payment methods come from the account's settings (payment_method_types is no longer
                                           # accepted since 2026-09-30); no redirect-based method, so no return_url is needed
                                           "automatic_payment_methods[enabled]": "true", "automatic_payment_methods[allow_redirects]": "never",
                                           "description": f"agentic-os gate {GATE}",
                                           "metadata[agentic_gate]": GATE, "metadata[agentic_gate_run]": run_id},
                       idem=f"gate-pi-{run_id}")
        body = pi.json if isinstance(pi.json, dict) else {}
        if pi.status != 200 or body.get("livemode") is not False or body.get("status") != "succeeded" or not str(body.get("latest_charge", "")).startswith(("ch_", "py_")):
            d = _error_details(body, self.key)
            raise RuntimeError(f"the test payment could not be created as a succeeded test-mode payment (HTTP {pi.status}, "
                               f"error type {d.get('type', 'none')}, code {d.get('code', 'none')}, param {d.get('param', 'none')}, "
                               f"message {d.get('message', 'none')!r}, livemode {body.get('livemode')!r}, status {body.get('status')!r})")
        charge = str(body["latest_charge"])
        self.objects.update(payment_intent=str(body.get("id", "")), charge=charge)
        self.say(f"payment {self.objects['payment_intent']} charge {charge}")

        # A1: the same key and body twice
        m1 = f"gate-{run_id}-a1"
        fa1 = self.kernel("a1")
        rc1 = self.settled(fa1, fa1.execute(self.request(m1, A1_AMOUNT, charge), ENV))
        n1 = self.note("A1 kernel execute", rc1)
        k1 = rc1.idempotency_key
        sent = self.tp.last_refund_post
        replay_id, replayed = "", False
        if sent is not None:
            again = self.tp.request("POST", API + "refunds", headers=sent[0], body=sent[1])
            replay_id = str((again.json or {}).get("id", "")) if again.status == 200 else ""
            replayed = bool(self.tp.log[-1].get("replayed"))
        rows = self.refunds_until(charge, lambda r: len(r) >= 1)
        self.check("A1", "same key, same body twice: Stripe answers with the same refund id and the charge has exactly one refund",
                   rc1.outcome is FinancialOutcome.APPLIED and bool(replay_id) and replay_id == rc1.provider_object_id and len(rows) == 1,
                   first_refund=rc1.provider_object_id, replayed_refund=replay_id, idempotent_replayed_header=replayed,
                   refunds_on_charge=[r.get("id") for r in rows], kernel=n1)

        # A2: the same key with a different body
        stripe_error, stripe_message, raw_status = "", "", 0
        if sent is not None:
            changed = dict(urllib.parse.parse_qsl(sent[1].decode()))
            changed["amount"] = str(int(changed.get("amount", "0")) + 1)
            bad = self.tp.request("POST", API + "refunds", headers=sent[0], body=urllib.parse.urlencode(changed).encode())
            stripe_error, raw_status = _error_type(bad.json), bad.status
            err = (bad.json or {}).get("error") if isinstance(bad.json, dict) else None
            stripe_message = redact(str(err.get("message") or ""), self.key)[:300] if isinstance(err, dict) else ""
        fa2 = self.kernel("a2")
        self.tp.hide_keys.add(k1)                                 # the first refund lags behind the list: the adapter sends
        rc2 = fa2.execute(self.request(m1, A1_AMOUNT + 1, charge), ENV)
        self.tp.hide_keys.discard(k1)
        n2 = self.note("A2 kernel execute, same key, other amount, list lagging", rc2)
        post2 = [e for e in self.tp.log if e["method"] == "POST" and e["path"] == "/v1/refunds" and e["idempotency"] == k1]
        fa2b = self.kernel("a2b")
        rc2b = fa2b.execute(self.request(m1, A1_AMOUNT + 1, charge), ENV)
        n2b = self.note("A2 kernel execute, same key, other amount, list current", rc2b)
        rows = self.refunds_on(charge)
        self.check("A2", "same key, different body: Stripe answers idempotency_error and the kernel holds the action UNKNOWN, never NOT_APPLIED",
                   raw_status == 400 and stripe_error == "idempotency_error"
                   and bool(post2) and post2[-1]["stripe_error"] == "idempotency_error"
                   and rc2.outcome is FinancialOutcome.UNKNOWN and rc2b.outcome is FinancialOutcome.UNKNOWN
                   and n2["action_receipt_status"] == "HELD" and n2b["action_receipt_status"] == "HELD" and len(rows) == 1,
                   raw_status=raw_status, raw_stripe_error=stripe_error, raw_stripe_message=stripe_message, kernel_post_stripe_error=post2[-1]["stripe_error"] if post2 else "",
                   kernel_list_lagging=n2, kernel_list_current=n2b, refunds_on_charge=[r.get("id") for r in rows])

        # A3: the answer is lost after the POST reached Stripe; probe, then retry through the kernel
        m3 = f"gate-{run_id}-a3"
        fa3 = self.kernel("a3")
        self.tp.drop_next_refund_post = True
        rc3 = fa3.execute(self.request(m3, A3_AMOUNT, charge), ENV)
        n3 = self.note("A3 kernel execute, answer dropped", rc3)
        k3 = rc3.idempotency_key
        landed = [r for r in self.refunds_until(charge, lambda r: any(_md_key(x) == k3 for x in r)) if _md_key(r) == k3]
        self.tp.hide_keys.add(k3)                                 # the list lags: the probe finds nothing and the kernel retries
        rc3b = self.settled(fa3, fa3.reconcile(rc3, ENV, trigger=SUPERVISOR))
        self.tp.hide_keys.discard(k3)
        n3b = self.note("A3 kernel reconcile", rc3b)
        retry = [e for e in self.tp.log if e["method"] == "POST" and e["path"] == "/v1/refunds" and e["idempotency"] == k3]
        with_k3 = [r for r in self.refunds_on(charge) if _md_key(r) == k3]
        self.check("A3", "answer lost after the POST: UNKNOWN, then probe and retry through the kernel give exactly one refund",
                   rc3.outcome is FinancialOutcome.UNKNOWN and len(landed) == 1 and rc3b.outcome is FinancialOutcome.APPLIED
                   and len(retry) == 2 and len(with_k3) == 1 and rc3b.provider_object_id == with_k3[0].get("id") == landed[0].get("id"),
                   first=n3, reconcile=n3b, refund_after_lost_answer=[r.get("id") for r in landed], refund_posts_with_key=len(retry),
                   retry_status=retry[-1]["status"] if retry else 0, retry_idempotent_replayed_header=bool(retry and retry[-1].get("replayed")),
                   refunds_with_key=[r.get("id") for r in with_k3])

        # A4: Stripe's list against the ledgers
        rows = self.refunds_on(charge)
        ledger_rows = self.ledger_rows()
        applied = {r["provider_object_id"]: r for r in ledger_rows if r["state"] == "applied" and r["provider_object_id"]}
        listed = {str(r.get("id")): r for r in rows}
        mismatched = [rid for rid, r in listed.items() if rid not in applied or _md_key(r) != applied[rid]["action"]
                      or r.get("amount") != applied[rid]["amount"]]
        missing = [rid for rid in applied if rid not in listed]
        ch = self.get(f"charges/{charge}")
        refunded = (ch.json or {}).get("amount_refunded") if ch.status == 200 else None
        total = sum(int(r.get("amount") or 0) for r in rows)
        self.objects["refunds"] = sorted(listed)
        self.check("A4", "the charge's refund list matches the kernel's ledgers",
                   not mismatched and not missing and len(listed) == 2 and refunded == total == A1_AMOUNT + A3_AMOUNT,
                   refunds_on_charge=sorted(listed), applied_in_ledgers=sorted(applied), not_in_ledgers_or_different=mismatched,
                   ledger_refund_missing_at_stripe=missing, charge_amount_refunded=refunded, sum_of_listed=total)

    def ledger_rows(self) -> List[Dict[str, Any]]:
        out = []
        for name, path in sorted(self.ledgers.items()):
            for row in _all_rows(path):
                rc = json.loads(row["receipt"]) if row.get("receipt") else {}
                out.append({"ledger": name, "action": row["key"], "state": row["state"], "amount": row.get("amount"),
                            "provider_object_id": str(rc.get("provider_object_id") or ""), "reason": redact(str(rc.get("reason") or ""), self.key)})
        return out


def _all_rows(path: str) -> List[Dict[str, Any]]:
    import sqlite3  # noqa: PLC0415
    from urllib.request import pathname2url  # noqa: PLC0415
    c = sqlite3.connect(f"file:{pathname2url(os.path.realpath(path))}?mode=ro", uri=True)
    try:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("SELECT * FROM financial_actions ORDER BY created")]
    finally:
        c.close()


def _connectors_info() -> Dict[str, Any]:
    from importlib import metadata  # noqa: PLC0415
    info: Dict[str, Any] = {}
    try:
        dist = metadata.distribution("redevops-connectors")
        info["version"] = dist.version
        direct = json.loads(dist.read_text("direct_url.json") or "{}")
        info["commit"] = (direct.get("vcs_info") or {}).get("commit_id", "")
    except Exception:  # noqa: BLE001
        pass
    return info


def _summary(report: Dict[str, Any]) -> str:
    lines = [f"# {GATE}: {report['result'].upper()}", "",
             f"- run: {report['run_id']} ({report['mode']}), {report['started_utc']} to {report['finished_utc']}",
             f"- key: a Stripe test-mode {report['key_kind']} key from ${KEY_ENV} (value never recorded)",
             f"- connectors: {report['connectors'].get('version', '?')} {report['connectors'].get('commit', '')}".rstrip(),
             f"- created in test mode: payment {report['objects_created']['payment_intent'] or '-'}, charge "
             f"{report['objects_created']['charge'] or '-'}, refunds {', '.join(report['objects_created']['refunds']) or '-'}; nothing deleted",
             "", "| id | result | assertion |", "|---|---|---|"]
    lines += [f"| {a['id']} | {'pass' if a['passed'] else 'FAIL'} | {a['title']} |" for a in report["assertions"]]
    if report.get("error"):
        lines += ["", f"Run error: {report['error']}"]
    lines += ["", "Redaction check: the console output, report.json and this file were scanned for the key's value and for any Stripe "
              "live- or test-key pattern before writing; none was found.", ""]
    return "\n".join(lines)


def _report_folder(folder: str) -> str:
    """Create the run's report folder (0700, new) under a writable ``--out``; '' when done, otherwise why not (no key material)."""
    parent = os.path.dirname(folder) or "."
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as e:
        return f"the --out directory cannot be created ({type(e).__name__})"
    if not os.path.isdir(parent) or not os.access(parent, os.W_OK | os.X_OK):
        return "the --out directory is not a writable directory"
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        return f"the report folder {os.path.basename(folder)} already exists (one run per second)"
    except OSError as e:
        return f"the report folder cannot be created ({type(e).__name__})"
    probe = os.path.join(folder, ".write-check")
    try:
        os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        os.unlink(probe)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.rmdir(folder)
        return f"the report folder is not writable ({type(e).__name__})"
    return ""


def run_gate(env: Mapping[str, str], *, out_root: str, transport: Any = None, label: str = "stripe_test_mode", settle_s: float = 1.0,
             out: Optional[TextIO] = None, stripe_version: str = VERSION_PIN) -> int:
    """Run the gate with the key in ``env[KEY_ENV]`` over ``transport`` (the real ``UrllibTransport`` when None); write the report under
    ``out_root``. Returns the exit code."""
    raw_key = env.get(KEY_ENV, "")
    key = raw_key if isinstance(raw_key, str) else ""
    say = Console(key, out)
    if not key_is_test_mode(key):
        say(f"refused: ${KEY_ENV} is {'not set' if not key else 'not a Stripe test-mode secret or restricted key'}; nothing was sent")
        return 2
    from agentic_os.integrations.financial import hardened_stripe_available  # noqa: PLC0415
    if not hardened_stripe_available():
        say("refused: the installed redevops-connectors has no hardened Stripe refund path (needs the release containing #32); nothing was sent")
        return 2
    started = _dt.datetime.now(_dt.timezone.utc)
    folder = os.path.join(os.path.expanduser(out_root), f"{label}_{started.strftime('%Y%m%dT%H%M%SZ')}")
    refused = _report_folder(folder)
    if refused:
        say(f"refused: {refused}; nothing was sent")
        return 2
    if transport is None:
        from redevops_connectors import UrllibTransport  # noqa: PLC0415
        transport = UrllibTransport()
    run_id = started.strftime("%Y%m%dt%H%M%S") + "-" + uuid.uuid4().hex[:8]
    tp = GateTransport(transport, key, stripe_version)
    workdir = tempfile.mkdtemp(prefix="stripe-gate-")
    gate = _Gate(key, tp, say, workdir, settle_s)
    error = ""
    say(f"{GATE}: run {run_id} ({label})")
    try:
        try:
            gate.run(run_id)
        except Exception as e:  # noqa: BLE001 - reported (redacted), never raised with key material
            error = redact(f"{type(e).__name__}: {e}", key)[:500]
            say(f"run error: {error}")
        try:
            ledger = gate.ledger_rows()
        except Exception as e:  # noqa: BLE001
            ledger = [{"error": redact(f"{type(e).__name__}: {e}", key)[:300]}]
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    finished = _dt.datetime.now(_dt.timezone.utc)
    ok = not error and len(gate.assertions) == 4 and all(a["passed"] for a in gate.assertions)
    stripe_errors = [{k: e.get(k) for k in ("n", "method", "path", "status", "stripe_version_sent", "response_request_id",
                                            "response_stripe_version", "error_details")} for e in tp.log if "error_details" in e]
    if not ok:
        for e in stripe_errors:                               # A2 expects idempotency_error answers; any other is the failure's cause
            d = e["error_details"] or {}
            say(f"stripe answered HTTP {e['status']} to {e['method']} {e['path']}: type {d.get('type', '-')}, code {d.get('code', '-')}, "
                f"param {d.get('param', '-')}, message {d.get('message', d.get('body', '-'))!r} (Stripe-Version sent: "
                f"{e['stripe_version_sent']}; request id {e['response_request_id'] or '-'})")
    report: Dict[str, Any] = {
        "gate": GATE, "result": "pass" if ok else ("error" if error else "fail"), "mode": label, "run_id": run_id,
        "started_utc": started.isoformat(timespec="seconds"), "finished_utc": finished.isoformat(timespec="seconds"),
        "key_kind": "restricted" if key.startswith(_TEST_KEY_PREFIXES[1]) else "secret", "connectors": _connectors_info(),
        "objects_created": gate.objects, "assertions": gate.assertions, "kernel_receipts": gate.receipts, "ledger": ledger,
        "requests": tp.log, "stripe_errors": stripe_errors, "error": error,
        "stripe_version": "connectors pin" if stripe_version == VERSION_PIN else (
            "none sent (account default)" if stripe_version == VERSION_ACCOUNT_DEFAULT else stripe_version),
        "redaction_check": {"scanned": ["console", "report.json", "summary.md"], "key_value_found": False, "key_pattern_found": False,
                            "console_lines_withheld": say.withheld},
    }
    report = json.loads(redact(json.dumps(report, default=str), key))
    text_json = json.dumps(report, indent=2, sort_keys=True) + "\n"
    text_md = _summary(report)
    console = "\n".join(say.lines)
    if say.withheld or any(leaks(t, key) for t in (text_json, text_md, console)):
        print("redaction self-check failed: key material was found in the gate's output; nothing was written", file=out or sys.stdout, flush=True)
        with contextlib.suppress(OSError):
            os.rmdir(folder)                                  # the empty folder made before the run
        return 3
    for name, text in (("report.json", text_json), ("summary.md", text_md)):
        fd = os.open(os.path.join(folder, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
    say(f"{report['result'].upper()}: report written to {folder}")
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tests.live.stripe_replay_gate", description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=os.environ.get("STRIPE_GATE_OUT_DIR", "stripe-gate-reports"),
                    help="directory the report folder is created in (default: $STRIPE_GATE_OUT_DIR or ./stripe-gate-reports)")
    ap.add_argument("--stripe-version", default=VERSION_PIN, metavar="VERSION",
                    help=f"the Stripe-Version every request sends: '{VERSION_PIN}' (default) keeps the connectors' pinned version, "
                         f"'{VERSION_ACCOUNT_DEFAULT}' sends none (the account's default applies), or a version such as 2025-03-31.basil")
    ap.add_argument("--loopback", action="store_true",
                    help="run against the in-process fake Stripe with a generated fake key (no network; the environment's key is not read)")
    args = ap.parse_args(argv)
    if args.stripe_version not in (VERSION_PIN, VERSION_ACCOUNT_DEFAULT) and not _VERSION.fullmatch(args.stripe_version):
        ap.error(f"--stripe-version must be {VERSION_PIN!r}, {VERSION_ACCOUNT_DEFAULT!r} or a version such as 2025-03-31.basil")
    if not args.loopback:
        return run_gate(os.environ, out_root=args.out, stripe_version=args.stripe_version)
    from tests._loopback_stripe import LoopbackStripe, LoopbackTransport  # noqa: PLC0415
    fake = {KEY_ENV: _TEST_KEY_PREFIXES[0] + "LOOPBACK" + secrets.token_hex(12)}
    with LoopbackStripe() as s:
        return run_gate(fake, out_root=args.out, transport=LoopbackTransport(s.port, timeout=10), label="stripe_loopback", settle_s=0.0,
                        stripe_version=args.stripe_version)


if __name__ == "__main__":
    sys.exit(main())
