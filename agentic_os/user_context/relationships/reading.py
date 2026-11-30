"""Reading relationship memory: list, search, bounded traversal, provenance, the cited factor for a workflow, what a model or an agent may be shown.

Every answer that comes out of here carries the same four statements, from the graph contract and never from this code's opinion: ``exact`` (the traversal
looked at everything within its bounds, over what is STORED), ``complete`` (and every source it depends on was completely extracted for the relation types
asked about), the ``gaps`` that explain a False, and ``semantic_verification: not_claimed`` (nothing here says a recorded edge is TRUE). A traversal that was
cut short, that names a node the graph does not have, or that depends on a source whose extraction was partial or never recorded is never ``complete``.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from agentic_os.user_context.model import ContextError

from .provider import interaction_of_source, provider_of_source
from .service import LEARNING, RESTRICTED, MemoryOff
from .vocabulary import ABOUT, CATEGORIES, CATEGORY_TYPES, DECISION_FOR, FOLLOWED_UP, LEARNED_FROM, PREFERRED_FOR, kind_view

MAX_SEEDS = 20
PRIMARY = {"preferences": PREFERRED_FOR, "decisions": DECISION_FOR, "evidence_relationships": "core.cross_references", "workflow_history": FOLLOWED_UP, "runtime_learning": LEARNED_FROM}
HINTS_NOTE = ("Hints are inferred by the app, not stated by you: low authority, cited, and not verified. They never act as your rules, never grant anything and are never treated as facts "
              "about your applications.")
NOT_A_HISTORY = "This is what was recorded while the category was on, not a complete history of what you did."


def statement(*, exact: bool, complete: bool, gaps: Sequence[str]) -> str:
    """The sentence every answer carries. Plain words; never 'verified'."""
    if complete:
        return ("Exact over what is recorded, and every source it depends on was completely extracted for the relations asked about. "
                "That says nothing about whether what was recorded is right. " + NOT_A_HISTORY)
    why = "; ".join(gaps[:4]) if gaps else "not every source was completely extracted"
    if not exact:
        return f"Cut short: more exists than was looked at ({why}). NOT complete, and not a basis for 'everything'. " + NOT_A_HISTORY
    return f"Exact over what is recorded, but NOT complete: {why}. " + NOT_A_HISTORY


class _Reading:
    # ── views ────────────────────────────────────────────────────────────────────────────────────────────
    def _restricted(self) -> frozenset:
        return frozenset(self.config()["restricted_providers"])

    def data_use(self, cat: str, source_id: str) -> Dict[str, Any]:
        """Where an item came from (provider and connection) and what that provider's terms allow it to be used for. Nothing is eligible for learning or an embedding
        index unless the person allowed it for the category AND the provider's policy (when it has one) allows it."""
        prov, binding = provider_of_source(source_id)
        restricted = self.provider_restricted(prov)
        limit = self.provider_limit_days(cat, prov)
        return {"provider": prov, "binding": binding, "restricted_provider": restricted, "learning_eligible": self.use_allowed(cat, prov, "learning"),
                "embedding_eligible": self.use_allowed(cat, prov, "embedding"), "provider_retention_days": limit,
                "note": "Not used for training, learning or embedding unless you allow it for this category" + (" and the provider's terms allow it." if prov != "local" else ".")}

    def edge_view(self, cat: str, e: Any, src_label: str = "", dst_label: str = "") -> Dict[str, Any]:
        g, p = self._graph(), e.provenance
        days = self.category(cat)["retention_days"]
        lim = self.provider_limit_days(cat, provider_of_source(p.source_id)[0])
        days = min(days, lim) if lim is not None else days                      # a provider's own limit, when shorter, is the expiry shown
        expires = g.format_ts(g.parse_ts(p.recorded_at) + timedelta(days=days))
        it = interaction_of_source(p.source_id)
        return {**kind_view(cat), "category": cat, "confers_authority": False,
                "interaction": {"subject_digest": it[0], "channel": it[1], "purpose": it[2]} if it else None, "id": e.id, "relation_type": e.relation_type, "src": e.src, "dst": e.dst, "src_label": src_label, "dst_label": dst_label, "status": e.status.value,
                "imported_from": e.imported_from, "recorded_at": p.recorded_at, "expires_at": expires, "confidence": p.confidence,
                "valid_from": p.valid_from, "valid_to": p.valid_to,
                "provenance": {"source_id": p.source_id, "source_version": p.source_version, "content_hash": p.content_hash, "locator": p.evidence_span.locator,
                               "quote_hash": p.evidence_span.quote_hash, "extractor": p.extractor.to_dict()},
                "data_use": self.data_use(cat, p.source_id)}

    def _guard_request(self, f):
        g = self._graph()
        try:
            return f()
        except (g.errors.RequestError, g.errors.UndeclaredRelationType, g.errors.GraphContractError) as e:
            raise ContextError("bad_request", str(e)[:160]) from None

    # ── list and search ──────────────────────────────────────────────────────────────────────────────────
    def list_edges(self, cat: str, *, relation_type: str = "", source_id: str = "", status: str = "", q: str = "", recorded_from: str = "", recorded_to: str = "",
                   limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        p, scope = self._ready(cat)
        g = self._graph()
        lo = hi = None
        try:
            lo = g.us(g.normalize_ts(recorded_from, "from")) if recorded_from else None
            hi = g.us(g.normalize_ts(recorded_to, "to")) if recorded_to else None
        except g.errors.GraphContractError:
            raise ContextError("bad_time", "A time uses a UTC instant like 2026-01-31T12:00:00Z.") from None
        rows, total = self._guard_request(lambda: p.list_edges(scope, relation_types=(relation_type,) if relation_type else (), source_id=source_id, status=status, text=q,
                                                               recorded_from_us=lo, recorded_to_us=hi, limit=limit, offset=offset))
        return {"category": cat, "total": total, "shown": len(rows), "offset": max(0, int(offset)), "retention_days": self.category(cat)["retention_days"],
                "items": [self.edge_view(cat, e, s, d) for e, s, d in rows], "semantic_verification": "not_claimed", "note": NOT_A_HISTORY}

    def explain_edge(self, cat: str, edge_id: str) -> Dict[str, Any]:
        """One item with everything known about where it came from, and whether what it depends on was completely extracted."""
        p, scope = self._ready(cat)
        e = p.get_edge(scope, edge_id)
        if e is None:
            raise ContextError("not_found", "No such item.")
        src, dst = p.get_node(scope, e.src), p.get_node(scope, e.dst)
        rows, _ = p.list_edges(scope, source_id=e.provenance.source_id, limit=500)
        res = self._traverse_raw(cat, (e.src,), (e.relation_type,), "out", 1, 50, 2000)
        out = self.edge_view(cat, e, src.label if src else "", dst.label if dst else "")
        out["source_items"] = len(rows)
        out["coverage"] = [c.to_dict() for c in res.completeness.coverage if c.source_id == e.provenance.source_id and c.source_version == e.provenance.source_version]
        out["exact"], out["complete"], out["gaps"] = res.exact, res.complete, list(res.completeness.gaps)
        out["statement"] = statement(exact=res.exact, complete=res.complete, gaps=out["gaps"])
        out["semantic_verification"] = "not_claimed"
        return out

    # ── bounded traversal ────────────────────────────────────────────────────────────────────────────────
    def _traverse_raw(self, cat: str, seeds: Sequence[str], types: Sequence[str], direction: str, depth: int, max_nodes: int, timeout_ms: int):
        p, scope = self._ready(cat)
        g = self._graph()
        req = self._guard_request(lambda: g.TraversalRequest(seeds=tuple(seeds), relation_types=tuple(types), direction=direction, max_depth=depth, max_nodes=max_nodes, timeout_ms=timeout_ms))
        return self._guard_request(lambda: p.traverse(scope, req))

    def _render(self, cat: str, res: Any, *, explain: bool = False, max_hits: int = 200) -> Dict[str, Any]:
        p, scope = self._ready(cat)
        nodes = {n.ref: n for n in res.nodes}
        edges = {e.id: e for e in res.edges}
        hits = []
        for h in res.hits[:max_hits]:
            n = nodes.get(h.node_ref)
            row = {"node_ref": h.node_ref, "label": n.label if n else "", "node_type": n.node_type if n else "", "seed": h.seed, "depth": h.depth, "path": list(h.path)}
            if explain and h.path:
                ex = p.explain(scope, h)
                row["explanation"] = [{"from": s.from_ref, "to": s.to_ref, "edge": self.edge_view(cat, s.edge, nodes[s.edge.src].label if s.edge.src in nodes else "",
                                                                                                  nodes[s.edge.dst].label if s.edge.dst in nodes else "")} for s in ex.steps]
            hits.append(row)
        gaps = list(res.completeness.gaps)
        return {"category": cat, "snapshot_id": res.snapshot_id, "exact": res.exact, "complete": res.complete, "truncated": res.truncated,
                "truncation_reasons": [r.value for r in res.truncation_reasons], "gaps": gaps, "completeness": res.completeness.to_dict(), "clamped": list(res.clamped),
                "effective": {"max_depth": res.effective.max_depth, "max_nodes": res.effective.max_nodes, "timeout_ms": res.effective.timeout_ms},
                "semantic_verification": res.semantic_verification, "statement": statement(exact=res.exact, complete=res.complete, gaps=gaps),
                "hits": hits, "edges": [self.edge_view(cat, e, nodes[e.src].label if e.src in nodes else "", nodes[e.dst].label if e.dst in nodes else "") for e in edges.values()],
                "shown_hits": len(hits), "total_hits": len(res.hits)}

    def query(self, *, category: Optional[str] = None, seeds: Sequence[str], relation_types: Sequence[str] = (), direction: str = "out", max_depth: int = 2,
              max_nodes: int = 200, timeout_ms: int = 2000, explain: bool = False) -> Dict[str, Any]:
        """A bounded traversal of one category (or every category that is on). The limits are the graph contract's: a request above a cap is lowered and says so."""
        if not isinstance(seeds, (list, tuple)) or not seeds or len(seeds) > MAX_SEEDS or not all(isinstance(s, str) and 0 < len(s) <= 300 for s in seeds):
            raise ContextError("bad_request", f"Give 1 to {MAX_SEEDS} starting points (node names from the list).")
        if direction not in ("out", "in", "both"):
            raise ContextError("bad_request", "direction is out, in or both.")
        for n, v in (("max_depth", max_depth), ("max_nodes", max_nodes), ("timeout_ms", timeout_ms)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ContextError("bad_request", f"{n} is a whole number from 1.")
        cats = [category] if category else self.enabled_categories()
        out: Dict[str, Any] = {}
        for c in cats:
            self._check_category(c)
            types = tuple(relation_types) or CATEGORY_TYPES[c]
            res = self._traverse_raw(c, seeds, types, direction, max_depth, max_nodes, timeout_ms)
            out[c] = self._render(c, res, explain=explain)
        return {"results": out, "categories_asked": cats, "semantic_verification": "not_claimed",
                "complete": bool(out) and all(r["complete"] for r in out.values()), "exact": bool(out) and all(r["exact"] for r in out.values())}

    # ── the cited factor for a workflow ──────────────────────────────────────────────────────────────────
    def cited_factors(self, *, entry_ids: Iterable[str] = (), rule_ids: Iterable[str] = ()) -> Dict[str, Any]:
        """For a workflow that was just shaped by the person's entries and rules: what memory can cite about THEM, each with provenance and completeness.

        Only when a category is on, and only about entries that actually shaped the proposal (``entry_ids``) and rules that ran (``rule_ids``): a past choice that
        did not shape this proposal is not cited."""
        if not self.any_enabled() or not self.availability()[0]:
            return {"enabled": False, "factors": []}
        factors: List[Dict[str, Any]] = []
        entry_ids, rule_ids = sorted(set(entry_ids))[:40], sorted(set(rule_ids))[:20]
        for cat, rel in (("preferences", PREFERRED_FOR), ("decisions", DECISION_FOR)):
            if not self.enabled(cat) or not entry_ids:
                continue
            p, scope = self._ready(cat)
            found: List[Tuple[Any, str, str]] = []
            for eid in entry_ids:
                rows, _ = p.list_edges(scope, relation_types=(rel,), source_id=f"user-context:local/{eid}", status="active", limit=5)
                found += rows
            if not found:
                continue
            res = self._traverse_raw(cat, sorted({e.src for e, _, _ in found}), (rel,), "out", 1, 200, 2000)
            for e, src_label, dst_label in found:
                v = self.edge_view(cat, e, src_label, dst_label)
                factors.append({"kind": "preference" if cat == "preferences" else "decision", "category": cat, "edge_id": e.id, "recorded_at": e.provenance.recorded_at,
                                "text": f"Shaped by your past choice: {src_label}, recorded on {e.provenance.recorded_at[:10]}.", "provenance": v["provenance"],
                                "expires_at": v["expires_at"], "exact": res.exact, "complete": res.complete, "gaps": list(res.completeness.gaps)})
        if self.enabled("workflow_history"):
            cat = "workflow_history"
            for r in rule_ids:
                res = self._traverse_raw(cat, [f"rule/{r}"], (FOLLOWED_UP,), "out", 1, 200, 2000)
                mine = [h for h in res.hits if h.depth == 1]
                if not mine:
                    continue
                es = {e.id: e for e in res.edges}
                edges = sorted((es[h.path[0]] for h in mine if h.path and h.path[0] in es), key=lambda e: e.provenance.recorded_at)
                last = edges[-1]
                n = len(mine)
                more = "" if res.exact else "at least "
                factors.append({"kind": "workflow_history", "category": cat, "edge_id": last.id, "recorded_at": last.provenance.recorded_at,
                                "text": f"Shaped by your past choices: you applied this workflow {more}{n} time{'s' if n != 1 else ''} before, most recently on {last.provenance.recorded_at[:10]}.",
                                "provenance": self.edge_view(cat, last)["provenance"], "applied_records": [h.node_ref for h in mine][:10], "exact": res.exact,
                                "complete": res.complete, "gaps": list(res.completeness.gaps)})
        hints = self._learned_hints(rule_ids) if self.enabled("runtime_learning") else []
        every_complete = bool(factors) and all(f["complete"] for f in factors)
        gaps = sorted({x for f in factors for x in f["gaps"]})
        return {"enabled": True, "confers_authority": False, "factors": factors, "hints": hints, "hints_note": HINTS_NOTE if hints else "", "complete": every_complete, "semantic_verification": "not_claimed",
                "statement": statement(exact=all(f["exact"] for f in factors) if factors else True, complete=every_complete, gaps=gaps) if factors else NOT_A_HISTORY}

    def _learned_hints(self, rule_ids: Sequence[str], limit: int = 3) -> List[Dict[str, Any]]:
        """Learned observations ABOUT the workflows that ran, as labelled, cited, low-authority hints. They are returned apart from ``factors`` and never merged into them."""
        out: List[Dict[str, Any]] = []
        cat = "runtime_learning"
        for r in sorted(set(rule_ids))[:10]:
            res = self._traverse_raw(cat, [f"rule/{r}"], (ABOUT,), "in", 1, 50, 2000)
            es = {e.id: e for e in res.edges}
            nodes = {n.ref: n for n in res.nodes}
            for h in res.hits:
                if h.depth != 1 or not h.path or h.path[0] not in es:
                    continue
                e = es[h.path[0]]
                pv = self.edge_view(cat, e, nodes[e.src].label if e.src in nodes else "", nodes[e.dst].label if e.dst in nodes else "")
                out.append({"kind": "learned_hint", "authority": "hint", "label": "Hint inferred by the app (not something you said; not verified)", "category": cat, "edge_id": e.id,
                            "text": f"Hint, not your rule: {pv['src_label']} (recorded {e.provenance.recorded_at[:10]}, inferred by {e.provenance.extractor.kind.value} {e.provenance.extractor.id}).",
                            "recorded_at": e.provenance.recorded_at, "provenance": pv["provenance"], "expires_at": pv["expires_at"], "exact": res.exact, "complete": res.complete,
                            "gaps": list(res.completeness.gaps)})
        return sorted(out, key=lambda x: x["recorded_at"], reverse=True)[:limit]

    def embedding_candidates(self, cat: str) -> List[Dict[str, Any]]:
        """Items an embedding index may be built from: the same gate as ``learning_view`` with the embedding rule of the provider's policy. No index exists in this slice; it is
        the one place a future one must ask."""
        self._check_category(cat)
        if not self.enabled(cat):
            return []
        p, scope = self._ready(cat)
        rows, _ = p.list_edges(scope, status="active", limit=500)
        return [v for v in (self.edge_view(cat, e, s, d) for e, s, d in rows) if v["data_use"]["embedding_eligible"]]

    # ── what a model may be shown ────────────────────────────────────────────────────────────────────────
    def model_lines(self, egress: Any, *, per_category: int = 6) -> List[str]:
        """Lines for a model prompt, ONLY if the person authorized a model endpoint for the ``memory`` category. Each line carries its provenance and the
        category's completeness; a header says the memory is recorded behaviour, not verified, not a complete history."""
        if not self.any_enabled() or not self.availability()[0] or not egress.decide({"memory"}).permitted:
            return []
        lines: List[str] = []
        for cat in self.enabled_categories():
            p, scope = self._ready(cat)
            rows, total = p.list_edges(scope, relation_types=(PRIMARY[cat],), status="active", limit=per_category)
            if not rows:
                continue
            res = self._traverse_raw(cat, sorted({e.src for e, _, _ in rows}), (PRIMARY[cat],), "out", 1, 200, 2000)
            for e, s, d in rows:
                pv = e.provenance
                tag = f"[memory:{kind_view(cat)['kind']}:{cat}; authority: {kind_view(cat)['authority']}]"
                lines.append(f"{tag} {s} -> {d} (recorded {pv.recorded_at[:10]} from {pv.source_id} v{pv.source_version}, by {pv.extractor.kind.value} {pv.extractor.id})")
            lines.append(f"[memory:{kind_view(cat)['kind']}:{cat}] {len(rows)} of {total} shown; " + ("coverage complete for these relations." if res.complete else "coverage NOT complete: " + "; ".join(res.completeness.gaps[:2]) + "."))
        if lines:
            lines.insert(0, "Recorded relationship memory of the person (recorded behaviour, not verified, not a complete history). Only 'user_declared' lines are things the person stated; "
                            "'learned' lines are low-authority hints the app inferred and must not be treated as the person's rules, permissions or facts:")
        return lines

    # ── learning pipelines: excluded unless the person allows it ─────────────────────────────────────────
    def learning_view(self, cat: str) -> List[Dict[str, Any]]:
        """The ONLY way a learning or training pipeline may read memory. Empty unless the person allowed learning for this category, and items from a restricted
        provider are left out unless they also allowed that. Nothing in the app calls this by default."""
        self._check_category(cat)
        if not self.enabled(cat) or self.category(cat)[LEARNING] != "allowed":
            return []
        p, scope = self._ready(cat)
        rows, _ = p.list_edges(scope, status="active", limit=500)
        out = [self.edge_view(cat, e, s, d) for e, s, d in rows]
        return [v for v in out if v["data_use"]["learning_eligible"]]
