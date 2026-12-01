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


class HttpAdapter(GovernedAdapter):
    """The same operations over HTTP against a Twenty-shaped CRM and a message endpoint. ``base_url`` and the credential come from the binding."""

    def __init__(self, mint: TicketMint, *, provider: str, base_url: str, credential: str, transport: Any = None, timeout: float = 10.0) -> None:
        super().__init__(mint)
        self.provider, self.base_url, self._credential, self.transport, self.timeout = provider, base_url.rstrip("/"), credential, transport, timeout

    def _call(self, method: str, path: str, *, body: Optional[dict] = None, token: str = "", params: Optional[dict] = None, write: bool = True) -> Any:
        import httpx   # noqa: PLC0415
        headers = {"Authorization": f"Bearer {self._credential}", "Content-Type": "application/json", **({"Idempotency-Key": token} if token else {})}
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as c:
                r = c.request(method, f"{self.base_url}{path}", json=body, params=params, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise DefiniteFailure("the provider could not be reached") from None                  # the request never left
        except httpx.TimeoutException:
            raise TimeoutError("the provider did not answer in time") from None                    # it may have done the work
        except httpx.TransportError:
            raise ConnectionError("the connection dropped") from None                              # likewise
        if 400 <= r.status_code < 500 and r.status_code not in (408, 504):
            raise DefiniteFailure(f"the provider refused the request (HTTP {r.status_code})")
        if r.status_code >= 500 or r.status_code in (408,):
            raise ConnectionError(f"the provider answered HTTP {r.status_code}: not known whether it was done")
        try:
            return r.json()
        except ValueError:
            raise ConnectionError("the provider's answer could not be read: not known whether it was done") from None

    def _deliver(self, effect: Effect, token: str) -> SendOutcome:
        op, p = effect.operation, effect.payload
        if op in ("email.message.send", "chat.message.send"):
            r = self._call("POST", "/v1/messages", token=token, body={"to": effect.subject, "channel": effect.channel, "text": str(p.get("text", "")), "billed_minor": effect.cost_minor})
            return SendOutcome("sent", provider_ref=str(r.get("id", "")))
        if op == "crm.person.upsert":
            first, last, email, phone, source = _person_parts(p)
            found = self._call("GET", "/rest/people", params={"filter": f"emails.primaryEmail[eq]:{email}"}, write=False)
            people = ((found.get("data") or {}).get("people")) or []
            if people:
                return SendOutcome("sent", provider_ref=str(people[0]["id"]))
            made = self._call("POST", "/rest/people", token=token, body={"name": {"firstName": first, "lastName": last}, "emails": {"primaryEmail": email},
                                                                       "phones": {"primaryPhoneNumber": phone}, "source": source})
            return SendOutcome("sent", provider_ref=str(((made.get("data") or {}).get("createPerson") or {}).get("id", "")))
        if op == "crm.opportunity.create":
            made = self._call("POST", "/rest/opportunities", token=token, body={"name": str(p["name"]), "stage": str(p.get("stage", "NEW")), "pointOfContactId": str(p["person_ref"])})
            return SendOutcome("sent", provider_ref=str(((made.get("data") or {}).get("createOpportunity") or {}).get("id", "")))
        if op == "crm.opportunity.update_stage":
            made = self._call("PATCH", f"/rest/opportunities/{p['opportunity_ref']}", token=token, body={"stage": str(p["stage"])})
            return SendOutcome("sent", provider_ref=str(((made.get("data") or {}).get("updateOpportunity") or {}).get("id", "")))
        raise DefiniteFailure(f"no adapter operation {op}")

    def lookup(self, effect: Effect) -> LookupResult:
        op, p = effect.operation, effect.payload
        try:
            if op in ("email.message.send", "chat.message.send"):
                r = self._call("GET", f"/v1/messages/by-token/{_token(effect)}", write=False)
                return LookupResult(True, provider_ref=str(r.get("id", "")))
            if op == "crm.person.upsert":
                rows = ((self._call("GET", "/rest/people", params={"filter": f"emails.primaryEmail[eq]:{p.get('email', '')}"}, write=False).get("data") or {}).get("people")) or []
                return LookupResult(True, provider_ref=str(rows[0]["id"])) if rows else LookupResult(False)
            if op in ("crm.opportunity.create", "crm.opportunity.update_stage"):
                rows = ((self._call("GET", "/rest/opportunities", write=False).get("data") or {}).get("opportunities")) or []
                if op == "crm.opportunity.update_stage":
                    hit = [o for o in rows if o["id"] == str(p["opportunity_ref"]) and o["stage"] == str(p["stage"])]
                else:
                    hit = [o for o in rows if o.get("pointOfContactId") == str(p["person_ref"]) and o["name"] == str(p["name"])]
                return LookupResult(True, provider_ref=str(hit[0]["id"])) if hit else LookupResult(False)
        except DefiniteFailure as e:
            if "HTTP 404" in str(e):
                return LookupResult(False)                  # the provider answered "no such thing": a definite absence
            return LookupResult(None, error=str(e))
        except Exception as e:  # noqa: BLE001
            return LookupResult(None, error=f"{type(e).__name__}")
        return LookupResult(None, error="no lookup for this operation")
