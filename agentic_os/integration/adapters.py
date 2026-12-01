"""Provider adapters for the outbound boundary. Every adapter is a :class:`GovernedAdapter`: it sends only with a dispatch ticket.

* ``SimAdapter``   drives the SQLite simulator (``sim.SimBackend``) directly: the fast tier, and what the crash and concurrency tests use,
                   because the simulated provider's state outlives any one process.
* ``HttpAdapter``  speaks the Twenty-shaped REST surface and the message endpoint over HTTP (``httpx``; a ``transport`` can be injected). The
                   same adapter is what a self-hosted or direct Twenty would be driven with, with ``base_url`` and the credential from the
                   connection: **which mode a connection is in is the binding's business, not the adapter's**.

Outcome rules (the part that matters for "never send twice"):

* the request never left (connection refused, DNS) or the provider answered a 4xx: ``DefiniteFailure`` (nothing happened);
* the provider answered 2xx: sent;
* a timeout, a 5xx, a dropped connection after the request was written: **unknown** (the effect may exist), and the outbox does not resend it.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

from .outbox import DefiniteFailure, Effect, EffectOutbox, LookupResult, SendOutcome
from .outbound import GovernedAdapter, TicketMint
from .sim import SimBackend, SimRejected, SimServerError, SimTimeout


def _person_parts(p: Mapping[str, Any]) -> tuple:
    return str(p.get("first", "")), str(p.get("last", "")), str(p.get("email", "")), str(p.get("phone", "")), str(p.get("source", ""))


class SimAdapter(GovernedAdapter):
    """Direct use of the simulator state. ``provider`` is the id of the connection's provider; the credential is the simulated key."""

    def __init__(self, mint: TicketMint, backend: SimBackend, *, provider: str, credential: str, dedup: bool = False) -> None:
        super().__init__(mint)
        self.backend, self.provider, self._credential, self.dedup = backend, provider, credential, dedup

    def _deliver(self, effect: Effect, token: str) -> SendOutcome:
        b, op, p = self.backend, effect.operation, effect.payload
        try:
            if op in ("email.message.send", "chat.message.send"):
                r = b.accept_message(credential=self._credential, token=token, recipient=effect.subject, channel=effect.channel, text=str(p.get("text", "")),
                                     billed_minor=effect.cost_minor, dedup=self.dedup)
                return SendOutcome("sent", provider_ref=r["id"])
            if op == "crm.person.upsert":
                first, last, email, phone, source = _person_parts(p)
                existing = b.people_by_email(email)
                if existing:                                                  # an upsert by the natural key: never a second person
                    return SendOutcome("sent", provider_ref=existing[0]["id"])
                return SendOutcome("sent", provider_ref=b.create_person(credential=self._credential, token=token, first=first, last=last, email=email, phone=phone, source=source)["id"])
            if op == "crm.opportunity.create":
                return SendOutcome("sent", provider_ref=b.create_opportunity(credential=self._credential, token=token, person_id=str(p["person_ref"]),
                                                                              name=str(p["name"]), stage=str(p.get("stage", "NEW")))["id"])
            if op == "crm.opportunity.update_stage":
                return SendOutcome("sent", provider_ref=b.set_stage(credential=self._credential, token=token, opportunity_id=str(p["opportunity_ref"]), stage=str(p["stage"]))["id"])
        except SimRejected as e:
            raise DefiniteFailure(f"{e.status} {e.reason}") from None
        except (SimTimeout, SimServerError):
            raise                                                              # not told whether it happened: the outbox records an unknown outcome
        raise DefiniteFailure(f"no adapter operation {op}")

    def lookup(self, effect: Effect) -> LookupResult:
        b, op, p = self.backend, effect.operation, effect.payload
        token = _token(effect)
        if op in ("email.message.send", "chat.message.send"):
            m = b.find_message(token)
            return LookupResult(True, provider_ref=m["id"]) if m else LookupResult(False)
        kind = {"crm.person.upsert": "person", "crm.opportunity.create": "opportunity", "crm.opportunity.update_stage": "stage"}.get(op)
        if kind is None:
            return LookupResult(None, error="no lookup for this operation")
        if op == "crm.person.upsert":                                           # natural key, as a real CRM lookup would be
            rows = b.people_by_email(str(p.get("email", "")))
            return LookupResult(True, provider_ref=rows[0]["id"]) if rows else LookupResult(False)
        r = b.find_by_token(kind, token)
        return LookupResult(True, provider_ref=str(r.get("id") or r.get("opportunity_id") or "")) if r else LookupResult(False)


def _token(effect: Effect) -> str:
    return EffectOutbox.provider_token(effect)


#: the logical stages the W1 workflow uses -> the stage values a stock Twenty opportunity accepts (v2.54.0: NEW, SCREENING, MEETING, PROPOSAL, CUSTOMER).
#: Found against a real Twenty: it answers 400 to ``WON`` and ``ENGAGED``. A workspace whose stage field was edited needs its own map (the ``stage_map`` argument).
TWENTY_STAGES: Mapping[str, str] = {"NEW": "NEW", "ENGAGED": "SCREENING", "SCREENING": "SCREENING", "MEETING": "MEETING", "PROPOSAL": "PROPOSAL", "WON": "CUSTOMER",
                                    "CUSTOMER": "CUSTOMER"}


class HttpRefused(DefiniteFailure):
    """A 4xx the provider answered: nothing was done. Carries the status and the provider's own message (never the request or a credential)."""

    def __init__(self, status: int, detail: str = "") -> None:
        super().__init__(f"the provider refused the request (HTTP {status})" + (f": {detail}" if detail else ""))
        self.status, self.detail = status, detail


def _retry_after(value: Any) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 1.0                                                          # an HTTP-date or nothing: wait the shortest window


def _detail(r: Any) -> str:
    """The provider's own explanation of a refusal, short and free of anything but its message list."""
    try:
        body = r.json()
        msgs = body.get("messages") or body.get("message") or body.get("error") or ""
        return (", ".join(str(m) for m in msgs) if isinstance(msgs, list) else str(msgs))[:160]
    except Exception:  # noqa: BLE001
        return ""


class HttpAdapter(GovernedAdapter):
    """The same operations over HTTP against a Twenty CRM (REST) and a message endpoint. ``base_url`` and the credential come from the binding.

    Behaviour taken from a real Twenty v2.54.0 (``docs/integrations/REAL_SERVICE_TIER.md``), not from the simulator:

    * a person's e-mail is unique (case-insensitively); a second create answers 400 "duplicate entry". The lookup is by ``ilike`` and compared here, and a duplicate answer
      to a create is resolved to the existing record (a race between two upserts of one lead ends with one person, both calls returning it);
    * the stock ``person`` object has no ``source`` field (400 "doesn't have any source field"): it is not sent;
    * the opportunity stage vocabulary is the provider's (``stage_map``); a stage with no entry is refused here, before a request;
    * Twenty answers **429** with ``Retry-After`` before the request is processed (the throttler is ahead of the handler; checked against the records afterwards):
      the call waits (at most ``max_retry_wait`` seconds per try, ``rate_limit_retries`` tries) and repeats it, then reports a definite ``rate_limited`` failure;
    * Twenty has no idempotency token: ``Idempotency-Key`` is sent (a provider that honours it, such as the message endpoint simulator, uses it) but a reconcile
      looks a CRM record up by its natural key (email; contact and name; the opportunity's current stage).
    """

    def __init__(self, mint: TicketMint, *, provider: str, base_url: str, credential: str, transport: Any = None, timeout: float = 10.0,
                 stage_map: Optional[Mapping[str, str]] = None, rate_limit_retries: int = 3, max_retry_wait: float = 5.0, sleep: Callable[[float], None] = None) -> None:
        super().__init__(mint)
        self.provider, self.base_url, self._credential, self.transport, self.timeout = provider, base_url.rstrip("/"), credential, transport, timeout
        self.stage_map = dict(stage_map) if stage_map is not None else (dict(TWENTY_STAGES) if provider == "twenty" else {})
        self.rate_limit_retries, self.max_retry_wait = rate_limit_retries, max_retry_wait
        import time as _t   # noqa: PLC0415
        self._sleep = sleep or _t.sleep
        self.calls: list = []                                           # (method, path, status): what this adapter asked of the provider (no bodies, no credential)

    def _stage(self, logical: str) -> str:
        if not self.stage_map:
            return logical
        got = self.stage_map.get(logical)
        if got is None:
            raise DefiniteFailure(f"the stage {logical!r} has no equivalent in this provider's vocabulary (nothing was sent)")
        return got

    def _unstage(self, provider_stage: str) -> set:
        return {k for k, v in self.stage_map.items() if v == provider_stage} | {provider_stage} if self.stage_map else {provider_stage}

    def _auth_headers(self) -> dict:
        """How this provider wants the credential presented (a bearer token for Twenty; a subclass for a provider with its own header)."""
        return {"Authorization": f"Bearer {self._credential}"}

    def _call(self, method: str, path: str, *, body: Optional[dict] = None, token: str = "", params: Optional[dict] = None, write: bool = True) -> Any:
        import httpx   # noqa: PLC0415
        headers = {**self._auth_headers(), "Content-Type": "application/json", **({"Idempotency-Key": token} if token else {})}
        for attempt in range(self.rate_limit_retries + 1):
            try:
                with httpx.Client(timeout=self.timeout, transport=self.transport) as c:
                    r = c.request(method, f"{self.base_url}{path}", json=body, params=params, headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                raise DefiniteFailure("the provider could not be reached") from None                  # the request never left
            except httpx.TimeoutException:
                raise TimeoutError("the provider did not answer in time") from None                    # it may have done the work
            except httpx.TransportError:
                raise ConnectionError("the connection dropped") from None                              # likewise
            self.calls.append((method, path.split("?")[0], r.status_code))
            if r.status_code == 429:                                                                   # refused before it was processed: safe to repeat
                wait = _retry_after(r.headers.get("retry-after"))
                if attempt < self.rate_limit_retries and wait <= self.max_retry_wait:
                    self._sleep(wait)
                    continue
                raise HttpRefused(429, f"rate_limited: the provider asked to wait {wait:g}s")
            break
        if 400 <= r.status_code < 500 and r.status_code not in (408, 504):
            raise HttpRefused(r.status_code, _detail(r))
        if r.status_code >= 500 or r.status_code in (408,):
            raise ConnectionError(f"the provider answered HTTP {r.status_code}: not known whether it was done")
        try:
            return r.json()
        except ValueError:
            raise ConnectionError("the provider's answer could not be read: not known whether it was done") from None

    # ── the CRM reads and lookups (Twenty REST) ───────────────────────────────────────────────────────
    def _list(self, path: str, key: str, flt: str) -> list:
        """Every record of a collection matching ``flt`` (a Twenty filter), following the cursor (at most ten pages of sixty)."""
        rows, after = [], ""
        for _ in range(10):
            params = {"filter": flt, "limit": 60, **({"starting_after": after} if after else {})}
            page = self._call("GET", path, params=params, write=False)
            rows += ((page.get("data") or {}).get(key)) or []
            info = page.get("pageInfo") or {}
            after = str(info.get("endCursor") or "")
            if not (info.get("hasNextPage") and after):
                break
        return rows

    def _find_person(self, email: str) -> Optional[dict]:
        want = email.strip().lower()
        for p in self._list("/rest/people", "people", f"emails.primaryEmail[ilike]:{want}"):
            if str(((p.get("emails") or {}).get("primaryEmail")) or "").strip().lower() == want:
                return p
        return None

    def _find_opportunities(self, person_id: str, name: str) -> list:
        return [o for o in self._list("/rest/opportunities", "opportunities", f"pointOfContactId[eq]:{person_id}") if o.get("name") == name]

    def _deliver(self, effect: Effect, token: str) -> SendOutcome:
        op, p = effect.operation, effect.payload
        if op in ("email.message.send", "chat.message.send"):
            r = self._call("POST", "/v1/messages", token=token, body={"to": effect.subject, "channel": effect.channel, "text": str(p.get("text", "")), "billed_minor": effect.cost_minor})
            return SendOutcome("sent", provider_ref=str(r.get("id", "")))
        if op == "crm.person.upsert":
            first, last, email, phone, _source = _person_parts(p)
            existing = self._find_person(email)
            if existing:
                return SendOutcome("sent", provider_ref=str(existing["id"]))
            body = {"name": {"firstName": first, "lastName": last}, "emails": {"primaryEmail": email}}
            if phone:
                body["phones"] = {"primaryPhoneNumber": phone}
            try:
                made = self._call("POST", "/rest/people", token=token, body=body)
            except HttpRefused as e:
                if e.status == 400 and "duplicate" in e.detail.lower():                  # another writer made the same person between the lookup and the create
                    again = self._find_person(email)
                    if again:
                        return SendOutcome("sent", provider_ref=str(again["id"]))
                raise
            return SendOutcome("sent", provider_ref=str(((made.get("data") or {}).get("createPerson") or {}).get("id", "")))
        if op == "crm.opportunity.create":
            made = self._call("POST", "/rest/opportunities", token=token, body={"name": str(p["name"]), "stage": self._stage(str(p.get("stage", "NEW"))), "pointOfContactId": str(p["person_ref"])})
            return SendOutcome("sent", provider_ref=str(((made.get("data") or {}).get("createOpportunity") or {}).get("id", "")))
        if op == "crm.opportunity.update_stage":
            made = self._call("PATCH", f"/rest/opportunities/{p['opportunity_ref']}", token=token, body={"stage": self._stage(str(p["stage"]))})
            return SendOutcome("sent", provider_ref=str(((made.get("data") or {}).get("updateOpportunity") or {}).get("id", "")))
        raise DefiniteFailure(f"no adapter operation {op}")

    def lookup(self, effect: Effect) -> LookupResult:
        op, p = effect.operation, effect.payload
        try:
            if op in ("email.message.send", "chat.message.send"):
                r = self._call("GET", f"/v1/messages/by-token/{_token(effect)}", write=False)
                return LookupResult(True, provider_ref=str(r.get("id", "")))
            if op == "crm.person.upsert":
                hit = self._find_person(str(p.get("email", "")))
                return LookupResult(True, provider_ref=str(hit["id"])) if hit else LookupResult(False)
            if op == "crm.opportunity.create":
                hit = self._find_opportunities(str(p["person_ref"]), str(p["name"]))
                return LookupResult(True, provider_ref=str(hit[0]["id"])) if hit else LookupResult(False)
            if op == "crm.opportunity.update_stage":
                one = ((self._call("GET", f"/rest/opportunities/{p['opportunity_ref']}", write=False).get("data") or {}).get("opportunity")) or {}
                want = self._stage(str(p["stage"]))
                return LookupResult(True, provider_ref=str(one["id"])) if one.get("stage") == want and one.get("id") else LookupResult(False)
        except HttpRefused as e:
            if e.status == 404:
                return LookupResult(False)                  # the provider answered "no such thing": a definite absence
            return LookupResult(None, error=str(e))
        except Exception as e:  # noqa: BLE001
            return LookupResult(None, error=f"{type(e).__name__}")
        return LookupResult(None, error="no lookup for this operation")
