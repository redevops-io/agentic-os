"""Adapters that put the repository's older provider clients behind the outbound boundary.

``adapters.py`` holds the two adapters W1 was built on (a simulator and a Twenty-shaped HTTP surface). This module holds the others: each wraps a client that
already existed and was reachable on its own (``world.connectors`` senders, the collaboration providers, ``MetaGraphPublisher``, ``PostizClient``,
``TwentyWriteClient``, a Lago refund), so the same effect can be made to happen through ``OutboundBoundary``: per-action approval bound to the content and the
connection, consent and provider policy where they apply, an atomic reservation, the outbox with its unknown-outcome rule, the audit chain. Every adapter here is a
:class:`GovernedAdapter`: it sends only with a ticket the boundary's mint issued for the effect, and while it sends ``dispatch_guard`` sees that ticket, which is
what lets the (now guarded) client act in the production profile.

The wrapped clients keep working as they did in the development and test profiles under an explicit opt-in; in production they refuse anything but this path
(``tests/test_boundary_migration.py``).

Outcome rules are the boundary's (``adapters.py``): a refusal the provider made, or a request that never left, is a :class:`DefiniteFailure`; anything that does not
say whether the provider did the work (an error after the request was written, an unreadable answer, a client that reports a bare failure) is **unknown** and the outbox
does not resend it. A client that cannot tell the two apart is treated as the second.

**FIXTURE-TESTED**: the tests drive these over injected transports and fakes; nothing here was run against a real provider.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional

from agentic_os.dispatch_guard import provider_effect

from .outbox import DefiniteFailure, Effect, LookupResult, SendOutcome
from .outbound import GovernedAdapter, TicketMint

OperationHandler = Callable[[Effect, str], SendOutcome]
LookupHandler = Callable[[Effect], LookupResult]


class ClientAdapter(GovernedAdapter):
    """A governed adapter over a table of ``operation -> handler``. A handler calls the legacy client and returns a :class:`SendOutcome`, or raises
    :class:`DefiniteFailure` (nothing happened) or any other exception (not known whether it happened)."""

    def __init__(self, mint: TicketMint, *, provider: str, operations: Mapping[str, OperationHandler], lookups: Optional[Mapping[str, LookupHandler]] = None) -> None:
        super().__init__(mint)
        self.provider, self.operations, self.lookups = provider, dict(operations), dict(lookups or {})

    def _deliver(self, effect: Effect, token: str) -> SendOutcome:
        fn = self.operations.get(effect.operation)
        if fn is None:
            raise DefiniteFailure(f"no adapter operation {effect.operation} for {self.provider}")
        return fn(effect, token)

    def lookup(self, effect: Effect) -> LookupResult:
        fn = self.lookups.get(effect.operation)
        return fn(effect) if fn else LookupResult(None, error="this adapter has no lookup for this operation")


# ═══ email ═════════════════════════════════════════════════════════════════════════════════════════════
def connector_email_op(connector: Any) -> OperationHandler:
    """``email.message.send`` through a ``world.connectors`` sender (Postmark, Gmail SMTP, a HubSpot or Apollo sequence): ``connector.send(to=, subject=, body=, tag=)``.
    These senders report a failure as ``error_code != 0`` without saying whether the message left, so a non-zero code is an unknown outcome."""
    @provider_effect("email.message.send")
    def send(e: Effect, token: str) -> SendOutcome:
        r = connector.send(to=e.subject, subject=str(e.payload.get("subject") or ""), body=str(e.payload.get("text") or ""), tag=str(e.message_class or e.purpose or "boundary"))
        if r.get("error_code", 1) == 0:
            return SendOutcome("sent", provider_ref=str(r.get("message_id") or ""))
        raise ConnectionError(f"the sender reported a failure ({str(r.get('error') or r.get('error_code'))[:80]}): not known whether it was sent")
    return send


def email_delivery_op(provider: Any, to_request: Callable[[Effect, str], Any], *, receipts: Any = None, suppression: Any = None) -> OperationHandler:
    """``email.message.send`` through the governed ``send_email`` bridge and an ``EmailDeliveryProvider``. ``to_request(effect, token)`` builds the
    ``EmailSendRequest`` (the contract carries content references, so how the body reaches the provider is the deployment's)."""
    from agentic_os.intelligence.email.bridge import send_email   # noqa: PLC0415
    from runtime_contracts.protocol import EmailDeliveryStatus, EmailSubmitFailure   # noqa: PLC0415

    @provider_effect("email.message.send")
    def send(e: Effect, token: str) -> SendOutcome:
        r = send_email(provider, to_request(e, token), receipts=receipts, suppression=suppression)
        if r.is_success():
            return SendOutcome("sent", provider_ref=r.provider_message_id)
        if r.status in (EmailDeliveryStatus.FAILED, EmailDeliveryStatus.DROPPED) and r.submit_failure in (
                EmailSubmitFailure.SUPPRESSED, EmailSubmitFailure.INVALID_RECIPIENT, EmailSubmitFailure.REJECTED, EmailSubmitFailure.NOT_ENTITLED):
            raise DefiniteFailure(f"{r.status.value}: {r.submit_failure.value}")
        raise ConnectionError(f"the delivery provider answered {r.status.value}: not known whether it was sent")
    return send


# ═══ chat ══════════════════════════════════════════════════════════════════════════════════════════════
def collaboration_chat_op(provider: Any) -> OperationHandler:
    """``chat.message.send`` through a ``collaboration`` provider (Slack, Teams, Google Chat, WhatsApp): the effect's subject is the channel or recipient."""
    from agentic_os.collaboration.contracts import OutboundMessage   # noqa: PLC0415

    @provider_effect("chat.message.send")
    def send(e: Effect, token: str) -> SendOutcome:
        if not provider.entitled():
            raise DefiniteFailure("the provider has no credential")
        mid = provider.post_message(OutboundMessage(channel=e.subject, text=str(e.payload.get("text") or "")))
        return SendOutcome("sent", provider_ref=str(mid or ""))
    return send


# ═══ publishing ════════════════════════════════════════════════════════════════════════════════════════
def postiz_publish_op(client: Any) -> OperationHandler:
    """``content.publish`` (the ``social.post.publish`` capability) through ``governed_writes.media.PostizClient``: ``kind`` is ``now`` or ``schedule``/``draft`` as Postiz names them; the effect carries
    the channel, the text, the optional uploaded media and the time. ``PostizClient`` raises ``NotApplied`` (it did not happen) or ``OutcomeUnknown``."""
    from agentic_os.governed_writes.apps import NotApplied   # noqa: PLC0415

    @provider_effect("content.publish", "postiz")
    def publish(e: Effect, token: str) -> SendOutcome:
        p = e.payload
        try:
            pid = client.create_post(kind=str(p.get("kind") or ("schedule" if p.get("scheduled_for") else "draft")), when=str(p.get("scheduled_for") or ""),
                                     channel=str(p.get("channel_ref") or ""), caption=str(p["text"]), media=p.get("media") or None)
        except NotApplied as ex:
            raise DefiniteFailure(str(ex)[:160]) from None
        return SendOutcome("sent", provider_ref=str(pid or token))
    return publish


def meta_publish_op(publisher: Any) -> OperationHandler:
    """``content.publish`` (the ``social.post.publish`` capability) through ``social.meta_graph.MetaGraphPublisher``: ``channel_ref`` is ``facebook:<page id>`` or ``instagram:<user id>``."""
    @provider_effect("content.publish", "meta")
    def publish(e: Effect, token: str) -> SendOutcome:
        p = e.payload
        kind, _, target = str(p.get("channel_ref") or "").partition(":")
        if kind == "facebook":
            r = publisher.publish_facebook(target, str(p["text"]), link=str(p.get("link") or ""))
        elif kind == "instagram":
            r = publisher.publish_instagram(target, str(p.get("media_ref") or ""), caption=str(p["text"]))
        else:
            raise DefiniteFailure("channel_ref must be facebook:<id> or instagram:<id>")
        if r.ok:
            return SendOutcome("sent", provider_ref=str(r.post_id or ""))
        raise ConnectionError(f"the publisher reported a failure ({str(r.error)[:80]}): not known whether it was posted")
    return publish


# ═══ CRM ═══════════════════════════════════════════════════════════════════════════════════════════════
def twenty_write_ops(client: Any) -> Dict[str, OperationHandler]:
    """``crm.person.upsert`` and ``crm.company.upsert`` through ``integrations.twenty_write.TwentyWriteClient``. The client's shadow mode (its default) writes nothing:
    the adapter reports that as a definite failure with a stable reason, never as a send."""
    def _done(r: Mapping[str, Any], key: str, token: str) -> SendOutcome:
        if r.get("shadow"):
            raise DefiniteFailure("shadow_mode: the Twenty write client is in shadow mode and wrote nothing")
        if r.get("error"):
            err = str(r["error"])
            if err.startswith(("lookup failed", "http 4", "domain missing")):
                raise DefiniteFailure(err[:160])
            raise ConnectionError(f"{err[:120]}: not known whether it was written")
        rec = r.get(key) or {}
        return SendOutcome("sent", provider_ref=str((rec or {}).get("id") or token))

    def person(e: Effect, token: str) -> SendOutcome:
        p = e.payload
        name = " ".join(x for x in (str(p.get("first") or ""), str(p.get("last") or "")) if x) or str(p.get("email"))
        return _done(client.upsert_person(name=name, email=str(p["email"])), "person", token)

    def company(e: Effect, token: str) -> SendOutcome:
        p = e.payload
        return _done(client.upsert_company(name=str(p["name"]), domain=str(p["domain"])), "company", token)
    return {"crm.person.upsert": person, "crm.company.upsert": company}


# ═══ billing ═══════════════════════════════════════════════════════════════════════════════════════════
def lago_refund_op(base_url: str, api_key: str, *, transport: Any = None, timeout: float = 15.0) -> OperationHandler:
    """``billing.refund.execute`` as a Lago credit note on one invoice: the refund is allocated over the invoice's fees (never above what is refundable) and is sent
    with the effect's idempotency token. Whatever the boundary approved (invoice, minor units, currency) is what is asked for; nothing is derived or defaulted."""
    base = base_url.rstrip("/")

    @provider_effect("billing.refund.execute", ("lago", "stripe"))                 # also refuses when this handler is called without the adapter's ticket in force
    def refund(e: Effect, token: str) -> SendOutcome:
        import httpx   # noqa: PLC0415
        p = e.payload
        amount = int(p["amount_minor"])
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "Idempotency-Key": token}
        try:
            with httpx.Client(timeout=timeout, transport=transport) as c:
                det = c.get(f"{base}/api/v1/invoices/{p['invoice_ref']}", headers=headers)
                if det.status_code >= 400:
                    raise DefiniteFailure(f"the invoice could not be read (HTTP {det.status_code})")
                inv = (det.json() or {}).get("invoice") or {}
                if str(inv.get("currency") or "").upper() != str(p["currency"]).upper():
                    raise DefiniteFailure("the invoice's currency is not the one approved")
                fees = [(f.get("lago_id"), int(f.get("amount_cents") or 0)) for f in (inv.get("fees") or []) if f.get("lago_id") and int(f.get("amount_cents") or 0) > 0]
                if amount > sum(a for _, a in fees):
                    raise DefiniteFailure("the amount exceeds what the invoice can refund")
                items, left = [], amount
                for fid, amt in fees:
                    if left <= 0:
                        break
                    take = min(amt, left)
                    items.append({"fee_id": fid, "amount_cents": take})
                    left -= take
                r = c.post(f"{base}/api/v1/credit_notes", headers=headers, json={"credit_note": {
                    "invoice_id": inv.get("lago_id") or p["invoice_ref"], "reason": "other", "credit_amount_cents": 0, "refund_amount_cents": amount, "items": items}})
        except DefiniteFailure:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise DefiniteFailure("the provider could not be reached") from None            # the request never left
        except httpx.HTTPError:
            raise ConnectionError("no usable answer from the provider: not known whether the refund was made") from None
        if 400 <= r.status_code < 500 and r.status_code not in (408,):
            raise DefiniteFailure(f"the provider refused the refund (HTTP {r.status_code})")
        if r.status_code >= 500 or r.status_code == 408:
            raise ConnectionError(f"the provider answered HTTP {r.status_code}: not known whether the refund was made")
        try:
            note = ((r.json() or {}).get("credit_note") or {})
        except ValueError:
            raise ConnectionError("the provider's answer could not be read: not known whether the refund was made") from None
        return SendOutcome("sent", provider_ref=str(note.get("lago_id") or token))
    return refund
