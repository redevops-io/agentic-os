"""What relationship memory records, in a small typed vocabulary.

``core.*`` types are the contract's own (``core.prefers``, ``core.decided``, ``core.observed_outcome``, ``core.caused_failure``); ours are declared in the
``x-agentic-os`` domain. Declaring a type is a statement about vocabulary, not about whether any edge is true.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

DOMAIN = "x-agentic-os"
VOCABULARY_DOCUMENT: Dict[str, Any] = {
    "schema": "aos.graph-vocabulary/v1", "domain": "agentic-os",
    "description": "Relationship memory of one person: preferences, decisions, workflow history and runtime learning.",
    "types": [
        {"name": "x-agentic-os.preferred_for", "directionality": "directed", "transitive": False, "closure": False,
         "description": "a preference applies to a workflow, an application or everything"},
        {"name": "x-agentic-os.decision_for", "directionality": "directed", "transitive": False, "closure": False,
         "description": "a decision, rule or objective the person set applies to a workflow, an application or everything"},
        {"name": "x-agentic-os.followed_up", "directionality": "directed", "transitive": False, "closure": False,
         "description": "a workflow the person defined was followed up with a record the person applied"},
        {"name": "x-agentic-os.applied_after", "directionality": "directed", "transitive": False, "closure": False,
         "description": "a follow-up record was applied after the record that triggered it"},
        {"name": "x-agentic-os.learned_from", "directionality": "directed", "transitive": False, "closure": False,
         "description": "something the runtime learned, with the reason it gave, from a piece of evidence"},
        {"name": "x-agentic-os.about", "directionality": "directed", "transitive": False, "closure": False,
         "description": "a learned observation is about a workflow, a record or an application (a hint for it, never a rule of it)"},
        {"name": "x-agentic-os.concerns", "directionality": "directed", "transitive": False, "closure": False,
         "description": "an applied record concerns a business identity (an opaque id owned by the identity contracts; memory never resolves it)"},
    ],
}

PREFERS, DECIDED, OBSERVED_OUTCOME, CAUSED_FAILURE = "core.prefers", "core.decided", "core.observed_outcome", "core.caused_failure"
PREFERRED_FOR, DECISION_FOR, FOLLOWED_UP, APPLIED_AFTER, LEARNED_FROM, ABOUT, CONCERNS = (
    f"x-agentic-os.{n}" for n in ("preferred_for", "decision_for", "followed_up", "applied_after", "learned_from", "about", "concerns"))

#: what a person can turn on: each category is its own graph scope (its own file, its own retention) and belongs to exactly ONE of four kinds
CATEGORIES: Tuple[str, ...] = ("preferences", "decisions", "evidence_relationships", "workflow_history", "runtime_learning")

#: The four KINDS of memory. They differ in authority, in default retention and in what deleting them implies, and they are labelled as such in storage (a scope each, with
#: the kind in its name), in every API answer and on every line shown to a model. ``data_class`` is the ProviderPolicy data-use class (runtime_contracts.integration) that
#: governs data sourced from a provider ("" for what the person wrote themselves).
KINDS: Dict[str, Dict[str, Any]] = {
    "user_declared": {"authority": "authoritative", "categories": ("preferences", "decisions"), "retention_days": 365, "max_retention_days": 3650, "data_class": "",
                      "authority_words": "You stated this. It is authoritative for what the app proposes, and it never changes an approval, a permission or a policy.",
                      "deletion_words": "Deleted only when you delete it or its retention lapses. Deleting an entry in Your context does not delete its memory, and the reverse."},
    "evidence_backed": {"authority": "evidence-bound", "categories": ("evidence_relationships",), "retention_days": 90, "max_retention_days": 3650, "data_class": "derived_relationships",
                        "authority_words": "A relationship found in a document or record you authorized, with a citation to it. It is only as good as the cited evidence and is never a statement of what you want.",
                        "deletion_words": "Deleted by item, by source document, or when retention (or the provider's own limit) lapses."},
    "episodic": {"authority": "record-of-events", "categories": ("workflow_history",), "retention_days": 90, "max_retention_days": 3650, "data_class": "execution_traces",
                 "authority_words": "A time-stamped record of what happened (a step you applied). It says what was done, not what you want done next.",
                 "deletion_words": "Deleted by item, source or time range, or when retention (or the provider's own limit) lapses."},
    "learned": {"authority": "hint", "categories": ("runtime_learning",), "retention_days": 30, "max_retention_days": 365, "data_class": "runtime_learning",
                "authority_words": "Something the app inferred. A low-authority hint: shown labelled and cited, never a constraint, a grant or a fact unless you explicitly promote it.",
                "deletion_words": "Deleted by item or source, when retention lapses, and with the evidence it cites: it never outlives that evidence."},
}
CATEGORY_KIND: Dict[str, str] = {c: k for k, v in KINDS.items() for c in v["categories"]}
CATEGORY_WORDS: Dict[str, str] = {
    "preferences": "Preferences you set in Your context (for example who follow-up tasks go to), with the date you set them.",
    "decisions": "Rules and objectives you set in Your context, with the date you set them.",
    "evidence_relationships": "Relationships found in documents or records you authorized, each citing its evidence.",
    "workflow_history": "Follow-up steps you applied: which workflow, which records, in what order, and when.",
    "runtime_learning": "What the app itself inferred from your applied work, each with the reason it gave and the evidence it points to. Hints only.",
}
#: relation types the evidence-backed category accepts (document and record relationships the closure contracts name)
EVIDENCE_TYPES: Tuple[str, ...] = ("core.depends_on", "core.derived_from", "core.cross_references", "core.defines", "core.uses_defined_term", "core.exception_to", "core.condition_of",
                                   "core.refines", "core.supersedes", "core.conflicts_with", "core.calls", "core.implements", "core.covered_by_test")
#: what each category may hold, so a recorder cannot put a fact in the wrong place
CATEGORY_TYPES: Dict[str, Tuple[str, ...]] = {
    "preferences": (PREFERS, PREFERRED_FOR),
    "decisions": (DECIDED, DECISION_FOR),
    "evidence_relationships": EVIDENCE_TYPES,
    "workflow_history": (FOLLOWED_UP, APPLIED_AFTER, CONCERNS),
    "runtime_learning": (LEARNED_FROM, ABOUT, OBSERVED_OUTCOME, CAUSED_FAILURE),
}
DEFAULT_RETENTION_DAYS: Dict[str, int] = {c: KINDS[CATEGORY_KIND[c]]["retention_days"] for c in CATEGORIES}
MIN_RETENTION_DAYS, MAX_RETENTION_DAYS = 1, 3650


def kind_view(cat: str) -> Dict[str, Any]:
    k = KINDS[CATEGORY_KIND[cat]]
    return {"kind": CATEGORY_KIND[cat], "authority": k["authority"], "authority_words": k["authority_words"], "deletion_words": k["deletion_words"]}


#: providers whose terms restrict how content from them may be used: nothing sourced from them is eligible for learning unless the person explicitly allows it
RESTRICTED_PROVIDERS = frozenset({"reddit"})


def vocabulary():
    from . import provider
    g = provider.load()
    return g.Vocabulary.core().extended(VOCABULARY_DOCUMENT)
