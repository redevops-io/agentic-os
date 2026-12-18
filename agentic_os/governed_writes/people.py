"""Which PERSON holds a credential: what separation of duties compares, never the credential's name.

A credential is a way to sign in. One person can hold several: the operator's HTTP Basic sign-in AND the deployment's admin token, or the
desktop session AND the operator sign-in stored on the same computer. Comparing credential names would then let one person propose with one
and approve with the other. So a request that names the person who proposed it (``GovernedWrites.request(on_behalf_of=...)``) is decided only
by a credential this module maps to ANOTHER person, and a workflow that needs a second person is not offered where none is known.

What a credential is: the principal ``agentic_os.products.principal.current_principal`` returns for a request, from a credential the SERVER
validated (the desktop gate's session -> ``local-owner``; the operator's HTTP Basic sign-in -> ``operator``; a control token -> ``admin``,
``approver:<tenant>`` or ``requester:<tenant>``; a declared ``principal.single_owner``). Nothing in a request body names a person.
``current_person`` is that principal mapped to a person.

Where people come from:

* ``AGENTIC_OS_PEOPLE`` (set by whoever runs the deployment): ``{"<person>": ["<credential>", ...]}``, the credentials each person holds:
  ``local-owner``, ``operator``, ``admin``, ``approver:<tenant>``, ``requester:<tenant>`` or a declared single owner's name. A credential
  listed for two people, or a value that is not such an object, names nobody (every comparison then fails closed).
* Without it, the deployment's own credentials (the desktop session, the operator sign-in, the admin token) are ONE person, the owner, and
  every other credential belongs to a person nobody named: it can never be shown to be someone else, so it never satisfies separation of
  duties.

Unknown is never "different": both sides must be named, and named differently.
"""
from __future__ import annotations

import json
import os
import re
from typing import Dict, List, Mapping, Optional

ENV = "AGENTIC_OS_PEOPLE"
#: the deployment's own credentials: one person (the owner) unless AGENTIC_OS_PEOPLE says otherwise
DEPLOYMENT = ("local-owner", "operator", "admin")
OWNER = "the deployment owner"
_PERSON = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._@-]{0,79}$")
_CREDENTIAL = re.compile(r"^(local-owner|operator|admin|(approver|requester):[A-Za-z0-9_.-]{1,64}|[A-Za-z0-9][A-Za-z0-9 ._@-]{0,79})$")
HOW = f"name who holds each credential in {ENV} (docs/WORKFLOW_TEMPLATES.md)"


class PeopleError(ValueError):
    pass


def declared(environ: Optional[Mapping[str, str]] = None) -> Optional[Dict[str, str]]:
    """{credential: person} from AGENTIC_OS_PEOPLE, or None when it is not set. Raises ``PeopleError`` when it is set and cannot be used."""
    raw = (os.environ if environ is None else environ).get(ENV, "").strip()
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        raise PeopleError(f"{ENV} is not valid JSON") from None
    if not isinstance(doc, dict) or not doc:
        raise PeopleError(f"{ENV} must be an object: person -> list of credentials")
    out: Dict[str, str] = {}
    seen: Dict[str, str] = {}
    for named, creds in doc.items():
        if not isinstance(named, str) or not _PERSON.match(named.strip()) or not isinstance(creds, list) or not creds:
            raise PeopleError(f"{ENV}: each person is a name with a non-empty list of credentials")
        person = " ".join(named.split()).casefold()           # "Robin", "robin " and "ROBIN" are one person
        if person in seen:
            raise PeopleError(f"{ENV}: two entries name the same person")
        seen[person] = named
        for c in creds:
            if not isinstance(c, str) or not _CREDENTIAL.match(c.strip()):
                raise PeopleError(f"{ENV}: {person!r} lists something that is not a credential")
            key = c.strip().casefold()
            if key in out and out[key] != person:
                raise PeopleError(f"{ENV}: one credential is listed for two people")
            out[key] = person
    return out


def person_of(credential: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """The person who holds this credential, or "" when that is not known (a mapping that cannot be used knows nobody)."""
    from agentic_os.agent_gateway.principals import canonical_id, is_agent_principal  # noqa: PLC0415
    cred = canonical_id(credential)
    if not cred or is_agent_principal(credential):
        return ""
    try:
        mapping = declared(environ)
    except PeopleError:
        return ""
    if mapping is not None:
        return mapping.get(cred, "")
    return OWNER if cred in DEPLOYMENT else ""


def _effective(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """{credential: person} as :func:`person_of` reads it now: the declared mapping, the default (the deployment's own credentials are the
    owner), or nobody at all when the declared mapping cannot be used."""
    try:
        mapping = declared(environ)
    except PeopleError:
        return {}
    return dict(mapping) if mapping is not None else {c: OWNER for c in DEPLOYMENT}


def snapshot(proposer: str, environ: Optional[Mapping[str, str]] = None) -> Dict[str, object]:
    """What a request records when it is proposed: the proposer's person and the people mapping in force then (with its digest). The
    decision is judged against it AND against the mapping in force at decision time, so changing AGENTIC_OS_PEOPLE after a launch does not
    make the launcher's other credential "someone else"."""
    import hashlib  # noqa: PLC0415
    people = _effective(environ)
    return {"person": person_of(proposer, environ), "people": people,
            "digest": hashlib.sha256(json.dumps(people, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def _person_in(people: Mapping[str, str], credential: str) -> str:
    from agentic_os.agent_gateway.principals import canonical_id, is_agent_principal  # noqa: PLC0415
    cred = canonical_id(credential)
    if not cred or is_agent_principal(credential):
        return ""
    return str(people.get(cred, "") or "")


def recorded_separation_refusal(recorded: object, proposer: str, approver: str,
                                environ: Optional[Mapping[str, str]] = None) -> str:
    """Why ``approver`` may not decide a request whose proposal recorded ``recorded`` (:func:`snapshot`), or "" when the approver is another
    known person both in the mapping recorded at the proposal and in the mapping in force now. Fails closed when the recording is missing."""
    if not isinstance(recorded, dict) or not recorded.get("person") or not isinstance(recorded.get("people"), dict):
        return ("it was not recorded which person proposed this, so it cannot be shown that another person decides (separation of duties): "
                "propose it again")
    proposer_then = str(recorded["person"])
    approver_then = _person_in(recorded["people"], approver)
    if not approver_then:
        return ("your credential belonged to no named person when this was proposed, so it cannot be shown that another person decides "
                f"(separation of duties): {HOW}")
    if approver_then == proposer_then:
        return "the person who proposed this cannot decide it, with this or any other of their credentials: another person must (separation of duties)"
    now = separation_refusal(proposer, approver, environ)
    if now:
        return now
    if person_of(approver, environ) == proposer_then:
        return "the person who proposed this cannot decide it, with this or any other of their credentials: another person must (separation of duties)"
    return ""


def current_person(single_owner: str = "") -> str:
    """The person behind the request being served: its validated principal (``products.principal.current_principal``) mapped by
    :func:`person_of`. "" when nobody is identified or the principal belongs to nobody named."""
    from agentic_os.products.principal import current_principal  # noqa: PLC0415
    return person_of(current_principal(single_owner) or "")


def separation_refusal(proposer: str, approver: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """Why ``approver`` may not decide what ``proposer`` (a person) proposed, or "" when they are known to be two different people."""
    a, b = person_of(proposer, environ), person_of(approver, environ)
    if not a or not b:
        return ("it is not known which person holds " + ("these credentials" if not a and not b else "the credential that proposed this"
                if not a else "your credential") + ", so it cannot be shown that another person decides (separation of duties): " + HOW)
    if a == b:
        return "the person who proposed this cannot decide it, with this or any other of their credentials: another person must (separation of duties)"
    return ""


def deciders(tenant: str) -> List[str]:
    """The credentials configured on this deployment that can decide a change of this tenant (what the decision route admits)."""
    from agentic_os.app_kit.route_authz import operator_credential  # noqa: PLC0415
    from agentic_os.mission.control_auth import ConfigError, approver_tokens, configured_token, tenant_limits  # noqa: PLC0415
    out: List[str] = []
    user, password = operator_credential()
    if user and password:
        out.append("operator")
    if configured_token():
        out.append("admin")
    try:
        if tenant in approver_tokens() and "writes:decide" in tenant_limits(tenant)[0]:
            out.append(f"approver:{tenant}")
    except ConfigError:
        pass
    return out


def another_decider(person: str, tenant: str, *, only: Optional[tuple] = None) -> str:
    """"" when a person other than ``person`` holds a credential that can decide this tenant's changes; otherwise why not. ``only``: the
    credentials that decide here when that is fixed (the installed app: its session, ``local-owner``, and nothing else)."""
    me = person_of(person)
    if not me:
        return f"this needs a second person to approve it, and it is not known which person holds your credential: {HOW}"
    others = sorted({p for p in (person_of(c) for c in (deciders(tenant) if only is None else only)) if p and p != me})
    if not others:
        return f"this needs a second person to approve it, and nobody but you can approve changes here: {HOW}"
    return ""


__all__ = ["ENV", "DEPLOYMENT", "OWNER", "PeopleError", "declared", "person_of", "current_person", "snapshot", "recorded_separation_refusal", "separation_refusal", "deciders", "another_decider"]
