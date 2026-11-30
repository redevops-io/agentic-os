"""``operations.record_followup``: a cross-application workflow the PERSON defines and Sidekick runs, shaped by their own context.

"When a deal is won, create an onboarding task and an invoice draft": the person writes that once, as a ``convention`` entry (a rule: a trigger in one
application and the records to propose in others). Sidekick holds no knowledge of any application: it reads the applications' own records through the
app store, matches the trigger, and PROPOSES the follow-up records. Nothing is written until the person applies a step. Every proposal says which of the
person's entries shaped it.

What the person's context controls (declared in ``SUPPORT``; only declared keys are ever read):

* ``followup.rules``           the workflows themselves (convention): trigger and steps, with ``{field}`` placeholders from the source record and the
                               values ``{owner}``, ``{due}``, ``{terms}``, ``{prefix}``, ``{today}`` from their preferences. No code, no other syntax.
* preferences (per application): owner, due-date offset, payment terms, title prefix, ordering, which field holds the amount.
* constraints:                 skip records below an amount; require the person's explicit acknowledgement above an amount. Constraints can only ADD care.
* objective:                   shown with the proposal as the reason it was ordered the way it was.
* ``followup.amount`` is a FACT: read from the record. A person's entry can never set it, and one that disagrees with the record loses.

What it can never do: approve anything, change an approval or a grant, or write on its own. ``apply_steps`` is called only from a route that needs the
person's own session, per step, after recomputing the proposal and checking it is still what the person was shown (a digest).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
from decimal import Decimal
import json
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from agentic_os import app_definitions as D
from agentic_os.user_context import ContextError, ContextKey, ContextSupport, UserContextStore, resolve
from agentic_os.user_context.model import Entry, canonical

from .capability import CapabilityDomain as DOM, CapabilityRegistry, Maturity as M, SidekickCapability, default_registry

CAPABILITY_ID = "operations.record_followup"
RULES_KEY = "followup.rules"
MAX_RULES_SCANNED = 20
MAX_STEPS = 5
MAX_RECORDS_SCANNED = 500
MAX_PROPOSALS = 20
_APP = re.compile(r"^[a-z][a-z0-9-]{1,47}$")
_COLL = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_FIELD = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_RULE_ID = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_VARS = ("owner", "due", "terms", "prefix", "today")


def validate_rule(rule: Any) -> Dict[str, Any]:
    """The rule in normal form, or a ContextError. Applied when it is saved and again before every use."""
    if not isinstance(rule, dict) or set(rule) - {"id", "title", "when", "then"}:
        raise ContextError("bad_rule", "A follow-up rule has an id, a title, a trigger (when) and steps (then).")
    rid = rule.get("id")
    if not isinstance(rid, str) or not _RULE_ID.match(rid):
        raise ContextError("bad_rule", "The rule's id is lower-case words joined by hyphens.")
    when = rule.get("when")
    if not isinstance(when, dict) or set(when) != {"app", "collection", "field", "equals"} or not _APP.match(str(when["app"])) \
            or not _COLL.match(str(when["collection"])) or not _FIELD.match(str(when["field"])) or not isinstance(when["equals"], (str, int, float, bool)):
        raise ContextError("bad_rule", "The trigger names an application, a collection, a field and the value that starts the workflow.")
    then = rule.get("then")
    if not isinstance(then, list) or not 1 <= len(then) <= MAX_STEPS:
        raise ContextError("bad_rule", f"A rule has 1 to {MAX_STEPS} steps.")
    steps = []
    for i, s in enumerate(then):
        if not isinstance(s, dict) or set(s) != {"app", "collection", "values"} or not _APP.match(str(s["app"])) or not _COLL.match(str(s["collection"])) \
                or not isinstance(s["values"], dict) or not s["values"] or len(s["values"]) > 20:
            raise ContextError("bad_rule", f"Step {i + 1} names an application, a collection and the values to propose.")
        vals = {}
        for k, v in s["values"].items():
            if not _FIELD.match(str(k)) or not isinstance(v, (str, int, float, bool)) or (isinstance(v, str) and len(v) > 300):
                raise ContextError("bad_rule", f"Step {i + 1}: a value must be text of 300 characters at most, a number or true/false.")
            vals[str(k)] = v
        steps.append({"app": s["app"], "collection": s["collection"], "values": vals})
    title = rule.get("title", "")
    if not isinstance(title, str) or len(title) > 80:
        raise ContextError("bad_rule", "The title is text of 80 characters at most.")
    return {"id": rid, "title": title, "when": dict(when), "then": steps}


SUPPORT = ContextSupport(
    CAPABILITY_ID, title="Follow-ups between your applications", terms=True,
    summary="When a record in one of your applications reaches a state you name, Sidekick proposes the records you defined in other applications. "
            "You apply each one yourself.",
    keys=(
        ContextKey(RULES_KEY, "convention", "object", "A workflow you define: the trigger and the records to propose.",
                   effect="Defines when a record in one application leads to proposed records in another.", validate=validate_rule),
        ContextKey("followup.amount", "fact", "number", "The amount on the source record (read from the application).",
                   effect="Evidence: your own entries cannot change it."),
        ContextKey("followup.amount_field", "preference", "string", "Which field of the source record holds the amount.", default="amount",
                   effect="Tells thresholds which field is the amount."),
        ContextKey("followup.owner", "preference", "string", "Who new follow-up records are assigned to ({owner}).", effect="Fills {owner} in the steps."),
        ContextKey("followup.due_days", "preference", "integer", "Days from today until a follow-up is due ({due}).", minimum=0, maximum=365, default=7,
                   effect="Fills {due} in the steps."),
        ContextKey("followup.payment_terms", "preference", "string", "Payment terms for invoices ({terms}).", effect="Fills {terms} in the steps."),
        ContextKey("followup.title_prefix", "preference", "string", "Text put before titles ({prefix}).", effect="Fills {prefix} in the steps."),
        ContextKey("followup.order", "preference", "string", "Which source records come first.", choices=("newest", "largest"), scopes=("global", "app"),
                   default="newest", effect="Orders the proposals."),
        ContextKey("followup.skip_below", "constraint", "number", "Do not propose follow-ups for records below this amount.", restrictive="max",
                   effect="Skips smaller records and says so."),
        ContextKey("followup.approval_over", "constraint", "number", "Records above this amount need your explicit acknowledgement before a step is applied.",
                   restrictive="min", effect="Marks the steps 'needs your explicit OK'."),
        ContextKey("followup.objective", "objective", "string", "What you are trying to achieve with follow-ups.", effect="Shown as the reason for the order."),
    ))

DESCRIPTOR = SidekickCapability(
    capability_id=CAPABILITY_ID, domain=DOM.OPERATIONS,
    summary="Propose the follow-up records you defined across your applications when a record reaches a state you named (a won deal, a signed contract), "
            "using your own preferences, rules and objectives. You apply each proposed record yourself.",
    intents=("follow up", "follow ups", "follow-up", "followups", "propose follow ups", "what follow ups do i owe", "after a deal is won", "won deal follow up",
             "what happens after a deal closes", "onboarding after a sale", "next steps after the sale"),
    optional_inputs=("record",), produced_artifacts=("FollowupProposal",), candidate_actions=("propose", "apply_step"),
    authority_requirements=("person.applies_each_step",),
    verification_contract="a proposal is recomputed and compared by digest before any step is applied; applying writes only through the application's own record API",
    maturity=M.L2_GENERALIZED, status="COMPLETE", code_ref="agentic_os/sidekick/followup.py", context_support=SUPPORT)


# ── templates ────────────────────────────────────────────────────────────────────────────────────────────────
class _Template(Exception):
    pass


def _plain(v: Any) -> str:
    """A value as it reads inside a sentence: -550, not -550.0; 2,964,713 stays 2964713 (a template is the person's own text, not a report); never 1e+06."""
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        return format(Decimal(repr(v)), "f")
    return str(v)


def _render(value: Any, record: Mapping[str, Any], vars_: Mapping[str, Any]) -> Any:
    if not isinstance(value, str):
        return value
    whole = _PLACEHOLDER.fullmatch(value)
    if whole:
        name = whole.group(1)
        if name in record:
            return record[name]
        if name in vars_:
            return vars_[name]
        raise _Template(name)

    def sub(m: "re.Match[str]") -> str:
        name = m.group(1)
        if name in record:
            return "" if record[name] is None else _plain(record[name])
        if name in vars_:
            return str(vars_[name])
        raise _Template(name)
    return _PLACEHOLDER.sub(sub, value)


def apply_terms(text: str, terms: Mapping[str, str]) -> str:
    """Read the person's own words as they defined them ("a win" means "won deal"), for matching what they asked."""
    out = text or ""
    for alias in sorted(terms, key=len, reverse=True):
        out = re.sub(r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])", terms[alias], out, flags=re.I)
    return out


_BARE = ("follow up", "follow ups", "follow-up", "followups")


def is_explicit_followup_intent(text: str, terms: Optional[Mapping[str, str]] = None) -> bool:
    """The person named the workflow: a specific phrase ("what follow ups do I owe", "after a deal is won") or their own word for it. The bare words "follow up" are
    not enough: a question about a clause in their contract says them too."""
    terms = terms or {}
    if apply_terms(text, terms) != (text or "") and any(p in apply_terms(text, terms).lower() for p in DESCRIPTOR.intents):
        return True
    t = (text or "").lower()
    return any(p in t for p in DESCRIPTOR.intents if p not in _BARE) or bool(re.search(r"\b(what|which|any|my|our|do i|should i|show|list|propose)\b[^?.]*\bfollow[ -]?ups?\b[^?.]*\b(owe|due|pending|open)\b", t))


def is_loose_followup_intent(text: str, terms: Optional[Mapping[str, str]] = None) -> bool:
    """Words that often, but not always, mean the workflow (bare "follow up" with "deal", "won", "sale" or "record")."""
    t = apply_terms(text, terms or {}).lower()
    return "follow" in t and ("up" in t or "-up" in t) and ("deal" in t or "won" in t or "sale" in t or "record" in t)


def is_followup_intent(text: str, terms: Optional[Mapping[str, str]] = None) -> bool:
    return is_explicit_followup_intent(text, terms) or is_loose_followup_intent(text, terms)


# ── propose ──────────────────────────────────────────────────────────────────────────────────────────────────
def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _scalar_eq(a: Any, b: Any) -> bool:
    return str(a).strip().lower() == str(b).strip().lower()


def money(v: float) -> str:
    """An amount as a person writes it: 7,601,834 (not 7.60183e+06); cents only when there are some."""
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"


def _sid(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:20]


def _entries_in_force(entries: Sequence[Entry]) -> List[Tuple[Entry, Dict[str, Any]]]:
    """Every enabled convention entry for this capability whose rule is well formed, with the normalised rule."""
    out = []
    for e in entries:
        if e.kind == "convention" and e.key == RULES_KEY and e.enabled:
            try:
                out.append((e, validate_rule(e.value)))
            except ContextError:
                continue
    return out


def _merge_provenance(into: Dict[str, Any], res: Any, used_for: str) -> None:
    for a in res.applied:
        row = into["applied"].setdefault(a["entry_id"], {**a, "used_for": []})
        if used_for not in row["used_for"]:
            row["used_for"].append(used_for)
    for s in res.skipped:
        into["skipped"].setdefault((s["entry_id"], s["reason"]), s)
    for c in res.conflicts:
        into["conflicts"].setdefault((c["key"], tuple(c["entry_ids"])), c)
    for d in res.discrepancies:
        into["discrepancies"].setdefault((d["key"], d["entry_id"]), d)
    for o in res.objectives:
        into["objectives"].setdefault(o["entry_id"], o)


def propose(entries: Sequence[Entry], app_store: Any, tenant: str, *, today: Optional[_dt.date] = None, only: Optional[Dict[str, str]] = None,
            limit: int = MAX_PROPOSALS) -> Dict[str, Any]:
    """The follow-ups the person's rules call for right now. Pure with respect to the stores: nothing is written."""
    today = today or _dt.date.today()
    prov: Dict[str, Any] = {"applied": {}, "skipped": {}, "conflicts": {}, "discrepancies": {}, "objectives": {}}
    all_rules = _entries_in_force(entries)
    rules = all_rules[:MAX_RULES_SCANNED]
    proposals: List[Dict[str, Any]] = []
    notes: List[str] = []
    if not rules:
        notes.append("You have not defined a follow-up workflow yet. Add one in Your context.")
    if len(all_rules) > MAX_RULES_SCANNED:
        notes.append(f"You have {len(all_rules)} workflows; only the first {MAX_RULES_SCANNED} were run.")
    for entry, rule in rules:
        # only rules that are in scope for the application they are triggered from (a rule saved for another application is not this one's)
        w = rule["when"]
        scope = resolve(SUPPORT, [entry], app_id=w["app"], workflow_id=CAPABILITY_ID)
        if not scope.conventions:
            continue
        try:
            records = app_store.records(tenant, w["app"], w["collection"], limit=MAX_RECORDS_SCANNED)
        except D.DefinitionError as e:
            notes.append(f"{rule['id']}: {str(e)[:120]}")
            continue
        if len(records) >= MAX_RECORDS_SCANNED:
            notes.append(f"{rule['id']}: only the first {MAX_RECORDS_SCANNED} records of {w['collection']} in {w['app']} were read; later ones were not looked at.")
        base0 = resolve(SUPPORT, entries, app_id=w["app"], workflow_id=CAPABILITY_ID)
        amount_field = base0.values.get("followup.amount_field", "amount")
        # a limit on amounts means nothing for a list that has no amount field at all (that is "not applicable"); a record whose amount is EMPTY in a list that has the field is
        # "missing", and a limit is never passed on a missing value
        try:
            amount_applicable = amount_field in {f["name"] for f in app_store.collection(tenant, w["app"], w["collection"])["fields"]}
        except Exception:  # noqa: BLE001
            amount_applicable = True
        if not amount_applicable and (base0.values.get("followup.approval_over") is not None or base0.values.get("followup.skip_below") is not None):
            notes.append(f"{rule['id']}: your limits on amounts do not apply to {w['collection']} in {w['app']}, because it has no '{amount_field}' field.")
        matched = []
        for rec in records:
            v = rec["values"]
            if w["field"] in v and _scalar_eq(v[w["field"]], w["equals"]):
                if only and (only.get("record_id") and rec["id"] != only["record_id"]):
                    continue
                matched.append(rec)
        for rec in matched:
            amount = _num(rec["values"].get(amount_field))
            facts = {"followup.amount": amount} if amount is not None else {}
            res = resolve(SUPPORT, entries, app_id=w["app"], workflow_id=CAPABILITY_ID, facts=facts)
            _merge_provenance(prov, res, f"{w['app']} (source)")
            rec_info = {"app": w["app"], "collection": w["collection"], "record_id": rec["id"], "amount": amount,
                        "summary": _summary(rec["values"])}
            proposal = {"proposal_id": "fp_" + _sid(entry.id, rec["id"]), "rule_id": rule["id"], "rule_entry": entry.id, "rule_title": rule["title"] or rule["id"],
                        "source": rec_info, "steps": [], "skipped": None, "order_key": (amount or 0.0, rec.get("updated_at", 0.0))}
            skip_below, over = res.values.get("followup.skip_below"), res.values.get("followup.approval_over")
            if skip_below is not None and amount is not None and amount < float(skip_below):
                proposal["skipped"] = {"reason": "below_your_minimum", "why": f"The amount {money(amount)} is below the {money(float(skip_below))} you set, so no follow-up is proposed.",
                                       "entry_id": res.sources.get("followup.skip_below")}
                proposals.append(proposal)
                continue
            for i, step in enumerate(rule["then"]):
                sres = resolve(SUPPORT, entries, app_id=step["app"], workflow_id=CAPABILITY_ID, facts=facts)
                _merge_provenance(prov, sres, f"{step['app']} (step {i + 1})")
                vars_ = {"owner": sres.values.get("followup.owner", ""), "terms": sres.values.get("followup.payment_terms", ""),
                         "prefix": sres.values.get("followup.title_prefix", ""), "today": today.isoformat(),
                         "due": (today + _dt.timedelta(days=int(sres.values.get("followup.due_days", 7)))).isoformat()}
                problems: List[str] = []
                values: Dict[str, Any] = {}
                try:
                    for k, v in step["values"].items():
                        rendered = _render(v, rec["values"], vars_)
                        if rendered not in ("", None):
                            values[k] = rendered
                except _Template as t:
                    problems.append(f"The placeholder {{{t}}} is not a field of the {w['collection']} record or one of your preferences.")
                existing: Optional[Dict[str, Any]] = None
                try:
                    col = app_store.collection(tenant, step["app"], step["collection"])
                    if not problems:
                        values = D.check_record(col["fields"], values)
                    existing = next((r for r in app_store.records(tenant, step["app"], step["collection"], limit=MAX_RECORDS_SCANNED)
                                     if r["id"] == _record_id(entry.id, rec["id"], i)), None)
                except D.DefinitionError as e:
                    problems.append(str(e)[:160])
                ack = over is not None and amount is not None and amount > float(over)
                why = [f"The amount {money(amount)} is above the {money(float(over))} you set, so this needs your explicit OK."] if ack else []
                if amount is None and amount_applicable and (over is not None or skip_below is not None):
                    # a limit cannot be checked against a value that is not there; it must not be passed by default
                    if over is not None:
                        ack = True
                        why.append(f"The amount of this record is not known, so I cannot check it against the {money(float(over))} you set. This needs your explicit OK.")
                    if skip_below is not None:
                        why.append(f"The amount of this record is not known, so I could not apply your minimum of {money(float(skip_below))}.")
                proposal["steps"].append({
                    "step_id": f"s{i + 1}", "app": step["app"], "collection": step["collection"], "values": values,
                    "record_id": _record_id(entry.id, rec["id"], i), "status": "already_applied" if existing else ("blocked" if problems else "proposed"),
                    "problems": problems, "needs_acknowledgement": bool(ack), "why": why})
            proposals.append(proposal)
    order = "newest"
    for a in prov["applied"].values():
        if a["key"] == "followup.order":
            order = a["value"]
    live = list(proposals)
    total = len(live)
    if total > limit:
        notes.append(f"{total} follow-ups match your workflows; {limit} are listed. The others were not dropped by your rules: narrow a workflow, raise your minimum, or "
                     "apply some of these and ask again." + (" Records with no known amount are listed last." if order == "largest" else ""))
    live.sort(key=lambda p: (-p["order_key"][0], -p["order_key"][1]) if order == "largest" else (-p["order_key"][1], p["proposal_id"]))
    out_props = []
    for p in live[:limit]:
        p = {k: v for k, v in p.items() if k != "order_key"}
        p["digest"] = hashlib.sha256(canonical(p)).hexdigest()
        out_props.append(p)
    objective = next(iter(prov["objectives"].values()), None)
    def _label(a: Dict[str, Any]) -> str:
        if a["key"] == RULES_KEY and isinstance(a["value"], dict):
            return str(a["value"].get("title") or a["value"].get("id") or "your workflow")
        if a.get("kind") == "term":
            return f"your word “{a['key']}”"
        d = SUPPORT.key(a["key"])
        return re.sub(r"\s*\([^)]*\)", "", d.description).rstrip(".") if d else a["key"]
    context = {"applied": sorted(({**a, "label": _label(a)} for a in prov["applied"].values()), key=lambda a: (a["key"], a["entry_id"])),
               "skipped": sorted(prov["skipped"].values(), key=lambda s: (s["entry_id"], s["reason"])),
               "conflicts": list(prov["conflicts"].values()), "discrepancies": list(prov["discrepancies"].values()),
               "order": order, "reason": (f"Ordered {'largest first' if order == 'largest' else 'newest first'}" + (f", toward your objective: {objective['value']}" if objective else "")) if out_props else ""}
    return {"capability_id": CAPABILITY_ID, "proposals": out_props, "context": context, "notes": notes, "today": today.isoformat(),
            "total": total, "shown": len(out_props), "truncated": total > len(out_props)}


def _record_id(entry_id: str, source_id: str, index: int) -> str:
    return "rec_fu_" + _sid(entry_id, source_id, str(index))


def _summary(values: Mapping[str, Any]) -> str:
    parts = [f"{k}: {v}" for k, v in list(values.items())[:4]]
    return "; ".join(parts)[:160]


# ── apply ────────────────────────────────────────────────────────────────────────────────────────────────────
def apply_steps(entries: Sequence[Entry], app_store: Any, tenant: str, *, proposal_id: str, digest: str, approve: Sequence[str], acknowledge: Sequence[str] = (),
                by: str, today: Optional[_dt.date] = None, on_applied: Optional[Callable[[List[Dict[str, Any]]], Any]] = None) -> Dict[str, Any]:
    """Apply the steps the person named, and only those. Recomputes the proposal first: if it is no longer what they were shown, nothing is written.

    ``on_applied`` (relationship memory's recorder) is called once with the steps that were NEWLY applied (ids only, no field of a record); it can never change
    what was applied, and whatever it raises is ignored: recording a memory is not a condition of applying a step."""
    cur = propose(entries, app_store, tenant, today=today)
    prop = next((p for p in cur["proposals"] if p["proposal_id"] == proposal_id), None)
    if prop is None or prop["digest"] != digest:
        return {"status": "stale", "message": "This proposal changed since you looked at it. Review it again.", "results": []}
    if prop["skipped"] is not None:
        return {"status": "refused", "message": prop["skipped"]["why"], "results": []}
    results = []
    applied_now: List[Dict[str, Any]] = []
    for step in prop["steps"]:
        sid = step["step_id"]
        if sid not in approve:
            results.append({"step_id": sid, "result": "not_requested"})
            continue
        if step["status"] == "already_applied":
            results.append({"step_id": sid, "result": "already_applied"})
            continue
        if step["status"] == "blocked":
            results.append({"step_id": sid, "result": "blocked", "problems": step["problems"]})
            continue
        if step["needs_acknowledgement"] and sid not in acknowledge:
            results.append({"step_id": sid, "result": "needs_acknowledgement", "why": step["why"]})
            continue
        try:
            rec = app_store.add(tenant, step["app"], step["collection"], step["values"], by=by, record_id=step["record_id"])
        except D.DefinitionError as e:
            results.append({"step_id": sid, "result": "refused", "problems": [str(e)[:160]]})
            continue
        results.append({"step_id": sid, "result": "applied", "record_id": rec["id"], "replayed": bool(rec.get("replayed"))})
        if not rec.get("replayed"):
            src = prop["source"]
            applied_now.append({"step_id": sid, "rule_id": prop["rule_id"], "rule_title": prop["rule_title"], "app": step["app"], "collection": step["collection"], "record_id": rec["id"],
                                "trigger": {"app": src["app"], "collection": src["collection"], "record_id": src["record_id"]}, "proposal_id": proposal_id,
                                "values_digest": hashlib.sha256(canonical(step["values"])).hexdigest()})
    if on_applied is not None and applied_now:
        try:
            on_applied(applied_now)
        except Exception:                                    # noqa: BLE001
            pass
    return {"status": "ok", "proposal_id": proposal_id, "results": results}


def register(registry: Optional[CapabilityRegistry] = None) -> str:
    """Make the capability discoverable (and its declared context visible to the context screen). Idempotent."""
    reg = registry or default_registry
    if reg.get(CAPABILITY_ID) is None:
        reg.register(DESCRIPTOR)
    return CAPABILITY_ID


register()

__all__ = ["CAPABILITY_ID", "SUPPORT", "DESCRIPTOR", "validate_rule", "propose", "apply_steps", "apply_terms", "is_followup_intent", "is_explicit_followup_intent", "is_loose_followup_intent", "register"]
