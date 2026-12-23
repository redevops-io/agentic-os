"""Scheduled follow-ups at the final outbound boundary.

Construct only inside the trusted application. A stable contact key covers all
channels/providers. The mandatory authorizer checks the exact destination,
content, route, tenant, action and existing execution authority. Never expose
raw adapters to an external agent. Dispatch failures retain the reservation.
Callback authenticity and case mapping must be verified by the host.
"""

import base64
import re
from dataclasses import dataclass
from xml.sax.saxutils import escape


@dataclass(frozen=True)
class Contact:
    tenant: str
    action: str
    channel: str
    recipient: str
    body: str
    subject: str = ""


class ClaimDenied(PermissionError):
    """The item is no longer eligible when dispatch tries to reserve it."""


class FollowUps:
    def __init__(self, queue, authorize, *, email=None, messenger=None, telephone=None):
        self.queue = queue
        self.authorize = authorize
        self.routes = {"email": email, "messenger": messenger, "telephone": telephone}

    def dispatch(self, contact: Contact):
        route = self.routes.get(contact.channel)
        if route is None or not contact.recipient or not contact.body:
            raise ValueError("missing follow-up route, destination or content")
        if self.authorize(contact, route) is not True:
            raise PermissionError("follow-up denied")
        if not self.queue.claim(contact.tenant, contact.action):
            raise ClaimDenied("missing, premature or closed follow-up")
        if contact.channel == "email":
            return route.send(
                to=contact.recipient, subject=contact.subject, body=contact.body
            )
        if contact.channel == "messenger":
            return route.send_text(contact.recipient, contact.body)
        return route(contact.recipient, contact.body)


class Telephone:
    """Twilio voice using the channels HTTP transport and literal spoken text.
    Configuration is supplied explicitly by the host. No automatic retries.
    """

    def __init__(self, sid, token, caller):
        if (
            not re.fullmatch(r"AC[0-9a-fA-F]{32}", sid)
            or not token
            or not re.fullmatch(r"\+[1-9]\d{6,14}", caller)
        ):
            raise ValueError("invalid voice configuration")
        self._sid, self._token, self._caller = sid, token, caller

    def __call__(self, to, body):
        from agentic_os.channels import _http_json

        if not re.fullmatch(r"\+[1-9]\d{6,14}", to):
            raise ValueError("invalid telephone destination")
        auth = base64.b64encode(f"{self._sid}:{self._token}".encode()).decode()
        status, result = _http_json(
            f"https://api.twilio.com/2010-04-01/Accounts/{self._sid}/Calls.json",
            {
                "From": self._caller,
                "To": to,
                "Twiml": f"<Response><Say>{escape(body)}</Say></Response>",
            },
            headers={"Authorization": f"Basic {auth}"},
            timeout=10.0,
            form=True,
        )
        if status != 201 or not isinstance(result, dict) or not result.get("sid"):
            raise RuntimeError(
                "uncertain voice submission; reconcile before proceeding"
            )
        return result["sid"]


def receive_callback(queue, source: bytes, verify):
    """Host verifier authenticates the provider, case, action, event and expected
    prior proof. A final response terminates only this business action. An
    explicit supersession is conditional on the expected proof still being active.
    """
    event = verify(source)
    if not isinstance(event, dict):
        raise PermissionError("unverified callback")
    if event["kind"] == "resolved":
        return queue.cancel(event["tenant"], event["action"])
    if event["kind"] == "revised":
        proof = queue.extract(event["replacement"])
        if (event["tenant"], event["action"]) != (proof["tenant"], proof["action"]):
            raise ValueError("callback scope mismatch")
        return queue.supersede(event["previous"], event["replacement"])
    raise ValueError("unsupported callback")
