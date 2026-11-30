"""The three ways something enters relationship memory, each only while its category is on, each with provenance.

* ``record_entry``     a preference, rule or objective the person wrote in Your context becomes edges to the thing it is about.
* ``record_applied``   a follow-up step the person applied becomes workflow-history edges (provenance: the applied record, the proposal, the time).
* ``record_learning``  the runtime may note something it learned, but ONLY with a reason and a reference to the evidence: there is no silent learning, and
                       a model-made note is never recorded as completely extracted.

Nothing is recorded for a category that is off. A recorder that cannot record something (a secret-looking value, a value too long to show) records the
source as PARTIALLY extracted, so a later answer that depends on it can never say "complete".
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from agentic_os.user_context.model import ContextError
from agentic_os.user_context.secrets_guard import find_secret

import re

from .vocabulary import (ABOUT, APPLIED_AFTER, CONCERNS, DECIDED, DECISION_FOR, EVIDENCE_TYPES, FOLLOWED_UP, LEARNED_FROM, PREFERRED_FOR, PREFERS, vocabulary)

MAX_LABEL = 480
PERSON = "person"
_IDENT = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_REF = re.compile(r"^[A-Za-z0-9_.:/#@-]{1,200}$")


def _tag(provider: str, binding: str = "") -> str:
    """``provider`` or ``provider#binding``: the part of a source id that says which provider (and which connection of it) an item came from."""
    return provider + (f"#{binding}" if binding else "")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")).hexdigest()


def _short(text: str, n: int = MAX_LABEL) -> Tuple[str, bool]:
    text = " ".join(str(text).split())
    return (text, False) if len(text) <= n else (text[: n - 1] + "…", True)


class _Recording:
    # ── building blocks ──────────────────────────────────────────────────────────────────────────────────
    def _now_ts(self) -> str:
        return self._graph().format_ts(self._clock())

    def _mk_node(self, cat: str, ref: str, node_type: str, label: str):
        g = self._graph()
        return g.Node(ref, node_type, self._scope(cat).ref, self._now_ts(), label)

    def _mk_edge(self, cat: str, relation: str, src: str, dst: str, *, source_id: str, source_version: str, content: Any, locator: str, quote: str,
                 extractor: Tuple[str, str, str], confidence: str = "1"):
        g = self._graph()
        prov = g.Provenance(source_id, source_version, g.content_hash({"sha256": _digest(content)}), g.EvidenceSpan(locator[:1000], g.quote_hash(quote)),
                            g.Extractor(*extractor), confidence, self._now_ts(), self._scope(cat).ref)
        return g.Edge(relation, src, dst, prov)

    def _cov(self, source_id: str, version: str, relations: Sequence[str], complete: bool):
        g = self._graph()
        st = g.CoverageStatus.COMPLETE if complete else g.CoverageStatus.PARTIAL
        return [g.CoverageRecord(source_id, version, r, st) for r in relations]

    def _commit(self, cat: str, nodes, edges, coverage) -> Dict[str, Any]:
        p, scope = self._ready(cat)
        with p.begin(scope) as tx:
            tx.upsert_nodes(nodes)
            tx.upsert_edges(edges)
            tx.record_coverage(coverage)
            res = tx.commit()
        if nodes:
            p.touch_nodes(scope, [n.ref for n in nodes], self._now_ts())      # shared nodes live as long as the newest edge on them (see provider.touch_nodes)
        return {"recorded": True, "category": cat, "edges_added": res.edges_added, "edges_unchanged": res.edges_unchanged, "snapshot_id": res.snapshot_id}

    @staticmethod
    def _skip(reason: str, cat: str = "") -> Dict[str, Any]:
        return {"recorded": False, "reason": reason, **({"category": cat} if cat else {})}

    # ── 1. entries from Your context ─────────────────────────────────────────────────────────────────────
    @staticmethod
    def entry_category(entry: Any) -> str:
        return {"preference": "preferences", "rule": "decisions", "objective": "decisions"}.get(entry.kind, "")

    def record_entry(self, entry: Any) -> Dict[str, Any]:
        """Record a context entry the person wrote, if its category is on. Never raises into the caller's workflow: a refusal is a result."""
        cat = self.entry_category(entry)
        if not cat:
            return self._skip("not_recorded_kind")
        if entry.source == "agent":
            return self._skip("agent_entry", cat)            # only what the person wrote or switched on themselves
        if not entry.enabled:
            return self._skip("entry_off", cat)
        if not self.enabled(cat):
            return self._skip("category_off", cat)
        ok, _ = self.availability()
        if not ok:
            return self._skip("unavailable", cat)
        src_id, version = f"user-context:local/{entry.id}", str(entry.version)
        rels = (PREFERS, PREFERRED_FOR) if cat == "preferences" else (DECIDED, DECISION_FOR)
        shown = entry.text if (entry.text and entry.value in (None, "")) else json.dumps(entry.value, ensure_ascii=False, default=str)
        label, cut = _short(f"{entry.key or entry.kind} = {shown}" if entry.key else f"{entry.kind}: {shown}")
        if find_secret(label):
            self._commit(cat, [], [], self._cov(src_id, version, rels, False))
            return self._skip("secret_detected", cat)
        subject_ref, subject_type, subject_label = (("everywhere", "scope", "everywhere") if entry.level == "global"
                                                    else (f"{entry.level}/{entry.ref}", entry.level, f"{entry.level} {entry.ref}"))
        node_ref = f"{entry.kind}/{entry.key or entry.id}@{entry.level}:{entry.ref}#{_digest([entry.value, entry.text])[:10]}"
        nodes = [self._mk_node(cat, PERSON, "person", "you"), self._mk_node(cat, node_ref, entry.kind, label), self._mk_node(cat, subject_ref, subject_type, subject_label)]
        common = dict(source_id=src_id, source_version=version, content=[entry.kind, entry.level, entry.ref, entry.key, entry.value, entry.text],
                      locator=f"entry:{entry.id}@v{entry.version}", quote=f"{entry.kind}|{entry.level}|{entry.ref}|{entry.key}|{_digest([entry.value, entry.text])}",
                      extractor=("human", "aos.user-context", "1"))
        edges = [self._mk_edge(cat, rels[0], PERSON, node_ref, **common), self._mk_edge(cat, rels[1], node_ref, subject_ref, **common)]
        out = self._commit(cat, nodes, edges, self._cov(src_id, version, rels, not cut))
        return {**out, "source_id": src_id, "complete_extraction": not cut}

    # ── 2. applied follow-up steps ───────────────────────────────────────────────────────────────────────
    def record_applied(self, applied: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """Record the follow-up steps the person applied (``followup.apply_steps`` reports them in ``applied_steps``). Ids only: no field of a record is stored."""
        cat = "workflow_history"
        if not applied:
            return self._skip("nothing_applied", cat)
        if not self.enabled(cat):
            return self._skip("category_off", cat)
        if not self.availability()[0]:
            return self._skip("unavailable", cat)
        nodes, edges, cov = [], [], []
        skipped, why = 0, ""
        for a in applied:
            rule, rid, app, coll = a["rule_id"], a["record_id"], a["app"], a["collection"]
            prov, binding = self._app_provider(app)
            if self.retention_for_recording(cat, prov):
                skipped, why = skipped + 1, "provider_forbids_retention"      # the provider's terms say this may not be kept: nothing about it is recorded
                continue
            trig = a["trigger"]
            created = f"record/{app}/{coll}/{rid}"
            trigger = f"record/{trig['app']}/{trig['collection']}/{trig['record_id']}"
            try:
                suffix = self.interaction_suffix(a.get("interaction"))
            except ContextError as e:
                skipped, why = skipped + 1, e.code                # consent does not stand for this interaction: nothing derived from it is kept
                continue
            src_id, version = f"followup:{_tag(prov, binding)}/{rid}{suffix}", "1"
            common = dict(source_id=src_id, source_version=version, content=[a.get("proposal_id"), a.get("step_id"), a.get("values_digest")],
                          locator=f"proposal:{a.get('proposal_id', '')}#{a.get('step_id', '')}", quote=f"{rule}|{a.get('step_id')}|{app}|{coll}|{rid}",
                          extractor=("rule", "aos.followup-recorder", "1"))
            nodes += [self._mk_node(cat, f"rule/{rule}", "workflow", _short(f"workflow {a.get('rule_title') or rule}", 200)[0]),
                      self._mk_node(cat, created, "record", f"{coll} record {rid} in {app}"),
                      self._mk_node(cat, trigger, "record", f"{trig['collection']} record {trig['record_id']} in {trig['app']}")]
            edges += [self._mk_edge(cat, FOLLOWED_UP, f"rule/{rule}", created, **common), self._mk_edge(cat, APPLIED_AFTER, created, trigger, **common)]
            rels = [FOLLOWED_UP, APPLIED_AFTER]
            for ident in [i for i in (a.get("identity_refs") or [])[:5] if isinstance(i, str) and _IDENT.match(i)]:
                # a business identity is owned by the identity contracts: memory holds only its opaque id, never resolves or stores anything about it
                nodes.append(self._mk_node(cat, f"identity/{ident}", "business_identity", f"business identity {ident}"))
                edges.append(self._mk_edge(cat, CONCERNS, created, f"identity/{ident}", **common))
                rels = [FOLLOWED_UP, APPLIED_AFTER, CONCERNS]
            cov += self._cov(src_id, version, rels, True)
        if not edges:
            return self._skip(why if skipped else "nothing_applied", cat)
        return {**self._commit(cat, nodes, edges, cov), "skipped_by_provider_terms": skipped}

    # ── 3. runtime learning: a reason and evidence, or nothing ───────────────────────────────────────────
    def record_learning(self, *, learned: str, reason: str, evidence_ref: str, extractor_kind: str = "rule", extractor_id: str, extractor_version: str,
                        confidence: str = "0.5", provider: str = "local", binding: str = "", subject: str = "", interaction: Optional[Mapping[str, Any]] = None, extraction: str = "partial") -> Dict[str, Any]:
        """Note something the runtime inferred. ``reason`` and ``evidence_ref`` are mandatory: the reason is kept with the note and shown wherever the note is, and the
        evidence reference is what a person follows to check it (when it names a source of this memory, the note is removed with that source). ``subject`` (a node such as
        ``rule/<id>``) is what the note is about. A note by a model is always recorded as partially extracted. A note is a low-authority hint: nothing here, or anywhere,
        turns it into a constraint, a grant or a fact (see ``promotion``)."""
        cat = "runtime_learning"
        for name, v, lo, hi in (("learned", learned, 3, 200), ("reason", reason, 10, 300), ("evidence_ref", evidence_ref, 3, 400)):
            if not isinstance(v, str) or not (lo <= len(v.strip()) <= hi):
                raise ContextError(f"{name}_required", f"A learned note needs a {name.replace('_', ' ')} of {lo} to {hi} characters: nothing is learned silently.")
        if extractor_kind not in ("rule", "model") or not extractor_id or not extractor_version:
            raise ContextError("extractor_required", "Say what noted this: a rule or a model, with its id and version.")
        if not _IDENT.match(str(provider)) or "/" in provider or "#" in provider or (binding and not _IDENT.match(str(binding))):
            raise ContextError("bad_provider", "A provider and a binding are short names.")
        if subject and not _REF.match(str(subject)):
            raise ContextError("bad_subject", "What a note is about is a node name such as rule/<id>.")
        if find_secret([learned, reason, evidence_ref]):
            raise ContextError("secret_detected", "That looks like a credential, so it was not recorded.")
        if not self.enabled(cat):
            raise ContextError("category_off", "Learning notes are not turned on, so nothing was recorded.")
        if not self.availability()[0]:
            raise ContextError("unavailable", "The graph store is not available, so nothing was recorded.")
        if self.retention_for_recording(cat, provider):
            raise ContextError("provider_forbids_retention", "That provider's terms do not allow keeping what it sourced, so nothing was recorded.")
        learn_ref = f"learning/{_digest([learned, reason, evidence_ref])[:16]}"
        ev_ref = f"evidence/{_digest(evidence_ref)[:16]}"
        src_id, version = f"learning:{_tag(provider, binding)}/{_digest(evidence_ref)[:16]}{self.interaction_suffix(interaction)}", "1"
        label, _ = _short(f"{learned.strip()} (because: {reason.strip()})")
        nodes = [self._mk_node(cat, learn_ref, "learning", label), self._mk_node(cat, ev_ref, "evidence", _short(evidence_ref, 200)[0])]
        common = dict(source_id=src_id, source_version=version, content=[learned, reason], locator=evidence_ref, quote=reason.strip(),
                      extractor=(extractor_kind, extractor_id, extractor_version), confidence=confidence)
        edges = [self._mk_edge(cat, LEARNED_FROM, learn_ref, ev_ref, **common)]
        rels = [LEARNED_FROM]
        if subject:
            nodes.append(self._mk_node(cat, subject, "subject", _short(subject, 200)[0]))
            edges.append(self._mk_edge(cat, ABOUT, learn_ref, subject, **common))
            rels.append(ABOUT)
        complete = extractor_kind == "rule" and extraction == "complete"
        out = self._commit(cat, nodes, edges, self._cov(src_id, version, rels, complete))
        self.audit("learn", "runtime", category=cat, extractor=extractor_id, complete=complete)
        return {**out, "source_id": src_id, "complete_extraction": complete, "authority": "hint"}

    # ── 4. evidence-backed relationships: only from a document or record that is authorized right now ──────
    def record_evidence_relationship(self, *, relation_type: str, src: str, dst: str, source_id: str, source_version: str, content_hash: str, locator: str, quote: str,
                                     extractor_kind: str = "rule", extractor_id: str, extractor_version: str, confidence: str = "0.7", provider: str = "local", binding: str = "",
                                     src_label: str = "", dst_label: str = "", interaction: Optional[Mapping[str, Any]] = None, extraction: str = "partial") -> Dict[str, Any]:
        """Record a relationship read from a document or record the person authorized, citing the exact place (``locator`` and the digest of the verbatim ``quote``).
        Refused when the source is not authorized for this session (``evidence_authorized``), when the provider's terms forbid keeping it, or when the relation type is not
        a document or record relation. Kept apart from what the person said: it is only as good as the cited evidence."""
        cat = "evidence_relationships"
        for name, v in (("src", src), ("dst", dst), ("source_id", source_id), ("source_version", source_version), ("locator", locator), ("quote", quote)):
            if not isinstance(v, str) or not v.strip():
                raise ContextError(f"{name}_required", f"An evidence-backed relationship needs {name.replace('_', ' ')}: the evidence is the whole point.")
        if not _IDENT.match(str(provider)) or "/" in provider or "#" in provider or (binding and not _IDENT.match(str(binding))):
            raise ContextError("bad_provider", "A provider and a binding are short names.")
        if extractor_kind not in ("rule", "model") or not extractor_id or not extractor_version:
            raise ContextError("extractor_required", "Say what read this: a rule or a model, with its id and version.")
        if not self.enabled(cat):
            raise ContextError("category_off", "Evidence-backed relationships are not turned on, so nothing was recorded.")
        if not self.availability()[0]:
            raise ContextError("unavailable", "The graph store is not available, so nothing was recorded.")
        try:
            name = vocabulary().resolve(relation_type).name
        except Exception:                                          # noqa: BLE001
            raise ContextError("bad_relation", "That relation type is not declared.") from None
        if name not in EVIDENCE_TYPES:
            raise ContextError("bad_relation", f"{name} is not a document or record relationship.")
        check = self.evidence_authorized
        if check is None or not check(source_id):
            raise ContextError("not_authorized", "That document or record is not authorized right now, so nothing was recorded from it.")
        if self.retention_for_recording(cat, provider):
            raise ContextError("provider_forbids_retention", "That provider's terms do not allow keeping what it sourced, so nothing was recorded.")
        if find_secret([src, dst, src_label, dst_label, quote]):
            raise ContextError("secret_detected", "That looks like a credential, so it was not recorded.")
        stored = f"evidence:{_tag(provider, binding)}/{source_id}{self.interaction_suffix(interaction)}"
        g = self._graph()
        try:
            prov = g.Provenance(stored, source_version, content_hash, g.EvidenceSpan(locator[:1000], g.quote_hash(quote)), g.Extractor(extractor_kind, extractor_id, extractor_version),
                                confidence, self._now_ts(), self._scope(cat).ref)
            edge = g.Edge(name, src, dst, prov)
            nodes = [self._mk_node(cat, src, "evidence_node", _short(src_label or src, 200)[0]), self._mk_node(cat, dst, "evidence_node", _short(dst_label or dst, 200)[0])]
        except g.errors.GraphContractError as e:
            raise ContextError("bad_evidence", str(e)[:160]) from None
        complete = extractor_kind == "rule" and extraction == "complete"
        out = self._commit(cat, nodes, [edge], self._cov(stored, source_version, (name,), complete))
        return {**out, "source_id": stored, "complete_extraction": complete, "authority": "evidence-bound"}
