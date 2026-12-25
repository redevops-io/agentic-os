"""The installed app's routes for a person to confirm or reject a model-proposed contract figure (owner decision D-A7).

* ``GET  /api/knowledge/fact-candidate?project=&slot=&candidate=``: the card the person reviews first (the sentence exactly as the
  document has it, the document, the slot, the proposed value, the model, the verifier and the checks as Context Runtime returned them),
  with its digest and whether this person may decide.
* ``POST /api/knowledge/fact-candidate/decision`` ``{project, slot, candidate, decision: confirm|reject, digest}``: records the decision.
  The person is the session the local gate validated and the time is the server's clock; neither is read from the body. A digest that
  no longer matches the current card is refused (409 ``stale``): the person decides only on what they were shown.
* ``GET  /api/knowledge/fact-confirmations?project=&slot=...``: the recorded decisions about these figures, each with the state the
  backend gives it now (``active``, or ``invalidated`` with the reason when a document or the verifier changed).

Every route needs the person's own session (``require_local_person``); the decision route is ``human_only``, so an agent or a service
never stands in for the person, whatever credential it carries. Everything is off while document answers are off
(``AGENTIC_OS_DOCUMENT_ANSWERS``), and unavailable while this build has no confirmation backend (agentic_os/knowledge/confirmations.py,
TODO(P5)). Nothing here decides whether a figure is in force: Context Runtime does.
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Callable, Dict, List, Optional

from fastapi import Body, HTTPException, Request

from agentic_os.app_kit.route_authz import RoutePolicy

from .desktop_api import require_local_person

WHY = "only the person who opened the installed app from its launcher: the session the local gate validated; an agent never confirms a figure"
DECISION_ROUTE = "POST /api/knowledge/fact-candidate/decision"
EXPORT_ROUTE = "POST /api/knowledge/answer-export"
_REF = re.compile(r"^[^\x00-\x1f]{1,1000}$")
MAX_SLOTS = 50

OFF_WORDS = "Answers from your documents are turned off on this installation, so there is nothing to confirm."
UNAVAILABLE_WORDS = "Confirming a model's proposal is not available in this version of the app."


def policies() -> Dict[str, RoutePolicy]:
    return {DECISION_ROUTE: RoutePolicy("knowledge.confirm_fact_candidate", "human_only", permission="writes:decide", rationale=WHY),
            EXPORT_ROUTE: RoutePolicy("knowledge.answer_export", "read_only",
                                      rationale="renders an answer for the person to keep; nothing is stored or changed")}


def _refused(status: int, code: str, words: str) -> HTTPException:
    return HTTPException(status, {"error": "refused", "code": code, "detail": words})


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mount(app: Any, *, backend: Any = None, clock: Optional[Callable[[], str]] = None) -> Dict[str, RoutePolicy]:
    """Add the routes. ``backend``: the confirmation backend (None: not available in this build). Returns the policies to merge."""
    from agentic_os.knowledge import confirmations as K
    from agentic_os.knowledge import facts
    app.state.fact_confirmations = backend
    path = getattr(backend, "path", None)
    if isinstance(path, str) and path:
        try:                                                      # Context Runtime's own decision store, next to the signed records
            def verify_record(c: Any, _b=backend) -> bool:       # the approvals check of a decision Context Runtime holds
                return _b.verify(c.record(), None, binding=c.binding) == ""
            facts.CONFIRMATION_STORE = facts.open_confirmation_store(path + ".runtime", verify_record)
            facts.forget_readers()
        except ImportError:
            facts.CONFIRMATION_STORE = None
    else:
        facts.CONFIRMATION_STORE = None
    from agentic_os.knowledge import facts_render as _fr
    _fr.CONFIRMATIONS = backend                                  # every consumer re-verifies a person's confirmation at use against this issuer
    now = clock or _utc_now

    def offered() -> bool:
        return facts.document_answers_enabled() and getattr(app.state, "fact_confirmations", None) is not None

    def gate(request: Request) -> Any:
        person = require_local_person(request)
        if not facts.document_answers_enabled():
            raise _refused(409, "document_answers_off", OFF_WORDS)
        if getattr(app.state, "fact_confirmations", None) is None:
            raise _refused(503, "unavailable", UNAVAILABLE_WORDS)
        return person

    def day(v: Any) -> str:
        import re as _re
        if not isinstance(v, str) or not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise HTTPException(422, {"error": "invalid", "detail": "as_of is a date, YYYY-MM-DD"})
        return v

    def ref(v: Any, name: str) -> str:
        if not isinstance(v, str) or not _REF.match(v):
            raise HTTPException(422, {"error": "invalid", "detail": f"{name} is required"})
        return v

    def resolution_for(project: str, slot: str, as_of: Optional[str] = None):
        """(the fact record of ``slot`` in the person's reader scope now, the document texts, the snapshot id, source names)."""
        from agentic_os.desktop_sources import current_session
        from agentic_os.knowledge import facts_render
        authority = getattr(app.state, "desktop_sources", None)
        if authority is None:
            raise _refused(503, "unavailable", UNAVAILABLE_WORDS)
        from agentic_os.knowledge import coverage
        scope = coverage.person_scope(authority, current_session.get(), project)
        readable = scope.readable
        try:
            res = facts.resolve(authority.indexer, [(s, p, i) for s, p, i, _n in readable], [slot], [], as_of=as_of)
        except facts.FactsUnavailable as e:
            raise _refused(409, e.reason, f"The figure cannot be checked now: {e.words}.") from None
        fact = res.context.fact(slot)
        parts = coverage.parts_of(authority.indexer, scope) if fact is not None else []
        if parts:                                                 # owner decision D6: a folder it cannot read now may bear on this figure
            judged = coverage.judge([fact], parts, authority.indexer, scope)
            if slot in judged.withheld:
                raise _refused(409, "not_indexed", f"The figure cannot be checked now: it is {judged.reason(slot)}.")
        presented = getattr(res, "presented", None)
        verdict = presented.verdict(slot) if presented is not None else None
        names = {}
        for _s, pid, sid, name in readable:
            fi = authority.indexer.facts_of(pid, sid) if hasattr(authority.indexer, "facts_of") else None
            if fi is not None:
                names[fi.registration_id] = name
        rec = facts_render.fact_record(fact, verdict) if fact is not None else None
        if rec is not None:
            try:                                                  # Context Runtime's cards of this reader scope (never serialised)
                rec["_cards"] = facts.cards(authority.indexer, [(s, p, i) for s, p, i, _n in readable])
            except facts.FactsUnavailable:
                rec["_cards"] = []
            rec["_readable"] = [(s, p, i) for s, p, i, _n in readable]
        return rec, res.texts, res.context.snapshot_id, names

    def current_inputs(project: str, as_of: Optional[str] = None):
        def read(slot: str, candidate: str):
            try:
                rec, texts, _sid, _n = resolution_for(project, slot, as_of)
            except HTTPException:
                return None
            return K.binding_view(rec, candidate, rec.get("_cards") or ()) if rec is not None else None
        return read

    def card_for(project: str, slot: str, candidate: str, as_of: Optional[str] = None, snapshot: Optional[str] = None,
                 fact_ref: Optional[str] = None, version: Optional[str] = None) -> Dict[str, Any]:
        """The card of ``candidate``, resolved for the date the answer was given for (``as_of``). The answer it came from is named by its
        snapshot or by the decision's fact_ref and resolution_version; when the resolution now is another one, the card is stale (409):
        it is never silently resolved for another date or state of the documents."""
        rec, texts, snapshot_id, names = resolution_for(project, slot, as_of)
        if rec is None:
            raise _refused(404, "not_found", "This figure is not in the documents you can read now.")
        if (snapshot is not None and snapshot != snapshot_id) or (fact_ref is not None and fact_ref != rec.get("fact_ref")) \
                or (version is not None and version != rec.get("resolution_version")):
            raise _refused(409, "stale", "This changed since you looked at it. Look at it again before deciding.")
        try:
            return K.candidate_card(rec, candidate, texts, snapshot_id, names, rec.get("_cards") or ())
        except K.ConfirmationRefused as e:
            raise _refused(e.status, e.code, e.words) from None

    @app.get("/api/knowledge/fact-candidate")
    def _card(request: Request, slot: str = "", candidate: str = "", project: str = "main", as_of: str = "", snapshot_id: str = "",
              fact_ref: str = "", resolution_version: str = "") -> Dict[str, Any]:
        gate(request)
        if not ((as_of and snapshot_id) or (fact_ref and resolution_version)):
            raise HTTPException(422, {"error": "invalid", "detail": "name the answer: as_of and snapshot_id, or fact_ref and resolution_version"})
        card = card_for(ref(project, "project"), ref(slot, "slot"), ref(candidate, "candidate"), day(as_of) if as_of else None,
                        ref(snapshot_id, "snapshot_id") if snapshot_id else None, ref(fact_ref, "fact_ref") if fact_ref else None,
                        ref(resolution_version, "resolution_version") if resolution_version else None)
        return {**card, "can_decide": True}

    @app.post("/api/knowledge/fact-candidate/decision")
    def _decide(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        require_local_person(request)                              # the person's own session, before anything else (human_only route)
        person = gate(request)
        if set(body) - {"project", "slot", "candidate", "decision", "digest", "fact_ref", "resolution_version", "as_of"} or body.get("decision") not in K.DECISIONS:
            raise HTTPException(422, {"error": "invalid", "detail": "body: {project?, slot, candidate, decision: confirm|reject, digest, fact_ref, resolution_version, as_of?}"})
        as_of = day(body["as_of"]) if body.get("as_of") else None
        slot, candidate, digest = ref(body.get("slot"), "slot"), ref(body.get("candidate"), "candidate"), ref(body.get("digest"), "digest")
        fact_ref, version = ref(body.get("fact_ref"), "fact_ref"), ref(body.get("resolution_version"), "resolution_version")
        # first: the submission names the CURRENT decision of this fact (its fact_ref and resolution_version), whatever else it says
        rec, _texts, _sid, _names = resolution_for(ref(body.get("project", "main"), "project"), slot, as_of)
        if rec is None:
            raise _refused(404, "not_found", "This figure is not in the documents you can read now.")
        if fact_ref != rec.get("fact_ref") or version != rec.get("resolution_version"):
            raise _refused(409, "stale", "This changed since you looked at it. Look at it again before deciding.")
        card = card_for(ref(body.get("project", "main"), "project"), slot, candidate, as_of)
        # the card is bound to the decision it was built from: another fact or resolution version is a stale card
        if card["digest"] != digest or fact_ref != card["fact_ref"] or version != card["resolution_version"]:
            raise _refused(409, "stale", "This changed since you looked at it. Look at it again before deciding.")
        decision = K.Decision(person=person.principal, at=now(), decision=body["decision"], slot_ref=slot, candidate_ref=candidate,
                              digest=digest, card=card)
        backend = app.state.fact_confirmations
        if hasattr(backend, "current"):
            backend.current = current_inputs(ref(body.get("project", "main"), "project"), as_of)
        if hasattr(backend, "handover"):
            # the signed decision goes to Context Runtime's confirmation API for the person's reader scope; it decides what it activates
            authority = app.state.desktop_sources

            from agentic_os.mission.approval import fact_signature_ref

            def handover(record: Dict[str, Any], authorise: Any, _readable=rec.get("_readable") or []) -> None:
                service = facts.confirmation_service(authority.indexer, _readable, authorise)
                if service is None:
                    return
                service.submit(record["binding"], "accept" if record["decision"] == "confirm" else "reject", person=record["person"],
                               approval_ref=record["approval_ref"], signature_ref=fact_signature_ref(record["approval_token"]),
                               at=record["at"])
            backend.handover = handover
        try:
            return {"record": backend.decide(decision)}
        except K.ConfirmationRefused as e:
            raise _refused(e.status, e.code, e.words) from None

    @app.get("/api/knowledge/fact-confirmations")
    def _records(request: Request) -> Dict[str, Any]:
        gate(request)
        slots: List[str] = [ref(s, "slot") for s in request.query_params.getlist("slot")][:MAX_SLOTS]
        backend = app.state.fact_confirmations
        _as_of = request.query_params.get("as_of")
        if hasattr(backend, "current"):
            backend.current = current_inputs(ref(request.query_params.get("project", "main"), "project"), day(_as_of) if _as_of else None)
        try:
            rows = backend.records(slots) if slots else []
        except K.ConfirmationRefused as e:
            raise _refused(e.status, e.code, e.words) from None
        # every record is stamped against the CURRENT decision of its fact (the version it was decided at is kept for history): a
        # rejection stays on the same proposal until its evidence changes, and an invalidation is drawn on the figure shown now
        project = ref(request.query_params.get("project", "main"), "project")
        as_of_q = request.query_params.get("as_of")
        current: Dict[str, Any] = {}
        for slot in set(r.get("slot_ref") for r in rows):
            try:
                rec, _t, _s, _n = resolution_for(project, slot, day(as_of_q) if as_of_q else None)
            except HTTPException:
                rec = None
            current[slot] = rec
        out = []
        for r in rows:
            row = {k: r.get(k) for k in K.RECORD_FIELDS if k in r}
            now = current.get(r.get("slot_ref"))
            row["decided_at_resolution_version"] = r.get("resolution_version")
            row["fact_ref"] = (now or {}).get("fact_ref") or r.get("fact_ref")
            row["resolution_version"] = (now or {}).get("resolution_version")
            out.append(row)
        return {"records": out}

    app.state.fact_confirmation_offered = offered
    app.state.answer_export_offered = lambda: facts.document_answers_enabled()

    @app.post("/api/knowledge/answer-export")
    def _export(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        """An answer from the person's documents as a record to keep: the SAME pipeline as Sidekick's closest passages (facts.from_response,
        one renderer), with the envelope forwarded unchanged and the server's verdicts. Nothing in it is shown as current unless a verdict
        permits it."""
        require_local_person(request)
        if not facts.document_answers_enabled():
            raise _refused(409, "document_answers_off", OFF_WORDS)
        question = body.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 500:
            raise HTTPException(422, {"error": "invalid", "detail": "body: {project?, question}"})
        from agentic_os.desktop_sources import current_session
        from agentic_os.knowledge import facts_render, search
        authority = getattr(app.state, "desktop_sources", None)
        if authority is None:
            raise _refused(503, "unavailable", UNAVAILABLE_WORDS)
        project = ref(body.get("project", "main"), "project")
        passages = search.search_as_person(authority, project, question)
        from agentic_os.knowledge import coverage
        scope = coverage.person_scope(authority, current_session.get(), project)
        _res, rendered = facts_render.resolve_and_render(authority.indexer, scope.readable, question, passages, scope=scope)
        out = {"schema": "agentic-os.answer-export/v1", "question": question, "citations": rendered.citations, "facts": rendered.fact_lines,
               "contract_facts": rendered.summary(), "resolution": rendered.resolution(), "verdict": rendered.verdict()}
        if rendered.coverage:
            out["coverage"] = rendered.coverage
        return out
    from agentic_os.knowledge import test_faults
    pols = policies()
    if test_faults.build_enabled():                             # a fault-injection TEST build only: never mounted in a production build
        @app.post("/api/test/fact-faults")
        def _faults(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
            require_local_person(request)
            return {"faults": sorted(test_faults.set_faults(body.get("faults") or []))}
        pols["POST /api/test/fact-faults"] = RoutePolicy("knowledge.test_fact_faults", "human_only", permission="writes:decide",
                                                         rationale="test builds only: makes answers fail as timeout or not_processed")
    return pols
