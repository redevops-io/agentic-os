"""Opt-in Mission service routes for a single tenant's approved follow-ups.

An internal scheduler ticks with an admin token. A trusted ingress forwards
the original Meta bytes and signature over an authenticated internal hop.
Never supply control tokens to a provider. The host maps immutable outbound
message IDs and expected senders to unique, never-recycled business actions
for which any direct text reply stops the scheduled reminder. No NLP or payload
field may choose a recipient, shorten a deadline or authorize a send.
"""

import hmac
import json

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .api_gate import GATE, admin_only, caller_of
from .followup import ClaimDenied, FollowUps


class ScheduledHost:
    def __init__(self, dispatch: FollowUps, *, tenant, select, replies, phone_id, app_secret):
        if not tenant or not phone_id or not isinstance(app_secret, bytes) or len(app_secret) < 16:
            raise ValueError("missing callback configuration")
        self.dispatch = dispatch
        self.tenant = tenant
        self.select = select
        self.replies = replies
        self.phone = phone_id
        self._secret = app_secret

    def tick(self):
        attempts = 0
        for action in self.dispatch.queue.due(self.tenant):
            contact = self.select(self.tenant, action)
            if contact is None:  # discretionary delay
                continue
            if (contact.tenant, contact.action) != (self.tenant, action):
                raise ValueError("unexpected follow-up scope")
            # Claim verifies the current proof again and survives send failures.
            try:
                self.dispatch.dispatch(contact)
            except ClaimDenied:
                # Another worker won or a revised wait superseded this snapshot.
                continue
            attempts += 1
        return {"attempts": attempts}

    def _stop(self, raw, signature):
        expected = "sha256=" + hmac.digest(self._secret, raw, "sha256").hex()
        if not signature.isascii() or not hmac.compare_digest(signature, expected):
            raise HTTPException(403, "invalid provider signature")
        targets = set()
        try:
            data = json.loads(raw)
            if data["object"] != "whatsapp_business_account":
                raise ValueError
            for entry in data["entry"]:
                for change in entry["changes"]:
                    if change["field"] != "messages":
                        continue
                    value = change["value"]
                    if value["metadata"]["phone_number_id"] != self.phone:
                        raise HTTPException(403, "wrong provider account")
                    for msg in value.get("messages", []):
                        ref = msg.get("context", {}).get("id")
                        if ref and msg.get("from") and msg.get("type") == "text" and msg["text"]["body"]:
                            targets.add((msg["from"], ref))
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise HTTPException(400, "invalid callback") from None
        stopped = 0
        for sender, ref in targets:
            action = self.replies(self.tenant, self.phone, sender, ref)
            if action:
                stopped += int(self.dispatch.queue.cancel(self.tenant, action))
        return {"stopped": stopped}

    def router(self):
        routes = APIRouter(prefix="/scheduled", dependencies=[GATE])

        def authenticated(request):
            if caller_of(request) is None or caller_of(request).anonymous:
                raise HTTPException(401, "authenticated scheduler required")

        @routes.post("/tick")
        @admin_only
        def tick(request: Request):
            authenticated(request)
            return self.tick()

        @routes.post("/whatsapp")
        @admin_only
        async def callback(request: Request):
            authenticated(request)
            signatures = request.headers.getlist("x-hub-signature-256")
            if len(signatures) != 1:
                raise HTTPException(403, "one provider signature required")
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 262144:
                    raise HTTPException(413, "callback too large")
                raw.extend(chunk)
            return await run_in_threadpool(self._stop, bytes(raw), signatures[0])

        return routes
