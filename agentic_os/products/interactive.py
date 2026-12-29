"""Read-only Sidekick views. Conversation history follows the authenticated bookmark lifetime."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid

from .principal import current_principal
from .schemas import REVIEW_CASE_ID, RUN_ID
from .tools import ProductTools

SCHEMA = "aos.interactive-view/v1"
CASE = "security.sentinel_get_case"
RUN = "quality.qa_get_run"
UNAVAILABLE = {
    "text": "View unavailable or revised. Reopen the source in this conversation.",
    "actions": [],
}


def _digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _principal(hub, product):
    actor = current_principal(hub.registry.single_owner)
    if not actor or not hub.spec(product):
        return None
    role, _, tenant = actor.partition(":")
    if role in ("approver", "requester"):
        from agentic_os.agent_gateway.product_capabilities import tenant_has_product

        if not tenant or not tenant_has_product(tenant, product):
            return None
    return _digest([actor, product, hub.spec(product).api_base])


def _rows(items, fields):
    return (
        [
            {
                k: v
                for k, v in r.items()
                if k in fields.split() and isinstance(v, (str, int, float, bool))
            }
            for r in items
            if isinstance(r, dict)
        ]
        if isinstance(items, list)
        else []
    )


def _project(tools, product, ref, kind, view_id, thread):
    def read(cap, key):
        if tools.product_for(cap) != product:
            return {}
        data = tools.call(cap, {kind + "_id": ref}).data
        candidate = data.get(key)
        return (
            candidate
            if data.get("product") == product and isinstance(candidate, dict)
            else {}
        )

    steps, bindings = [], {}

    def step(sid, label, *blocks):
        refs = []
        for i, (block, name, rows) in enumerate(blocks):
            key = f"{sid}.{i}"
            bindings[key] = {
                "name": name,
                "rows": rows,
                "empty": "No records available from this source.",
            }
            refs.append({"kind": block, "binding": key})
        steps.append(
            {
                "id": sid,
                "label": label,
                "blocks": refs,
                "intents": ["ask_sidekick", "native"],
                "inputs": [
                    {"id": "filter", "kind": "bounded_text"},
                    {"id": "selection", "kind": "record_select"},
                ],
            }
        )

    if kind == "case":
        c = read(CASE, "case")
        s = c.get("summary") or c.get("case") or c
        if s.get("case_id") != ref:
            return None
        title, status = "Case investigation", s.get("status")
        t = c.get("runtime_timeline") or {}
        coverage = _rows(
            [t] if t else [], "finding_status effect_status revision next_cursor"
        )
        if coverage:
            coverage[0]["issues"] = [
                issue for issue in t.get("issues", []) if isinstance(issue, str)
            ]
        actions = _rows(c.get("actions_detail"), "request_id state capability digest")
        step(
            "triage",
            "Triage",
            ("status", "Case", _rows([s], "case_id title status severity case_type")),
            ("source_coverage", "Runtime coverage", coverage),
        )
        step(
            "timeline",
            "Reconstruct",
            (
                "timeline",
                "Runtime events · current page",
                _rows(
                    t.get("items"),
                    "event_id event_type source sequence event_time received_at actor mission_id session_id operation_id capability_id target parent_event_id result_status digest evidence_status decision",
                ),
            ),
        )
        step(
            "investigate",
            "Investigate",
            (
                "evidence",
                "Evidence",
                _rows(c.get("evidence"), "artifact_id kind source sha256 acquired_at"),
            ),
            (
                "assertions",
                "Findings",
                _rows(c.get("findings"), "finding_id claim status confidence"),
            ),
        )
        step("remedy", "Compare remediation", ("changes", "Proposed actions", actions))
        step("dispatch", "Dispatch", ("status", "Action decisions", actions))
        step(
            "verify",
            "Verify",
            (
                "receipt",
                "Independent effect",
                _rows([t] if t else [], "effect_status revision"),
            ),
        )
    else:
        r = read(RUN, "run")
        if (r.get("id") or r.get("run_id")) != ref:
            return None
        title, status = "Release readiness", r.get("state")
        e = read("quality.qa_get_evidence", "evidence") if r.get("bundle") else {}
        if e.get("run_id") != ref:
            e = {}
        assertions = []
        for a in e.get("assertions", []):
            if not isinstance(a, dict):
                continue
            item = _rows(
                [a],
                "assertion_id step_id lane_id native_status expected observed actual",
            )[0]
            verdict = a.get("verdict") or {}
            item.update(
                _rows([verdict], "state reason_code")[0]
                if isinstance(verdict, dict)
                else {}
            )
            provenance = (
                verdict.get("provenance") if isinstance(verdict, dict) else None
            )
            if isinstance(provenance, dict):
                item.update(_rows([provenance], "assertion_digest")[0])
            assertions.append(item)
        events = read("quality.qa_run_events", "events")
        run = _rows(
            [r],
            "id run_id profile target_id state outcome level level_ceiling estimate_digest",
        )
        step("select", "Target", ("status", "Scope", run))
        step(
            "coverage",
            "Coverage",
            (
                "source_coverage",
                "Lanes",
                _rows(e.get("lanes"), "lane_id state outcome engine platform reason"),
            ),
        )
        step(
            "diagnose",
            "Diagnose",
            ("assertions", "Assertions", assertions),
            (
                "timeline",
                "Runner events",
                _rows(events.get("items"), "seq type label at"),
            ),
        )
        step("decide", "Decide", ("changes", "Frozen request", run))
        step("follow", "Follow run", ("status", "Progress", run))
        step(
            "verify",
            "Verify",
            (
                "receipt",
                "Evidence integrity",
                _rows(
                    [e] if e else [],
                    "manifest_digest plan_digest independent_restatement ceiling",
                ),
            ),
            (
                "receipt",
                "Verification",
                _rows([e.get("verification")], "accepted assurance"),
            ),
        )
    spec = tools.hub.spec(product)
    base = spec.ui_url.rstrip("/").removesuffix("/ui")
    path = "/ui/cases/" if kind == "case" else "/ui/runs/"
    return {
        "schema": SCHEMA,
        "view_id": view_id,
        "native_url": base + path + ref,
        "revision": _digest([ref, bindings]),
        "origin": {"product": product, "kind": kind, "ref": ref, "thread_id": thread},
        "title": title,
        "status": status,
        "availability": "available",
        "steps": steps,
        "bindings": bindings,
    }


def _explain(question, view, step, selected):
    """Choose a bounded explanation using current fields only. No tools are chosen by the question."""
    bindings = view["bindings"]
    run = view["origin"]["kind"] == "run"
    text = question.casefold()
    missing = re.search(
        r"\b(missing|gaps?|incomplete|absent|unknown|unavailable|skipped)\b", text
    )
    failure = re.search(r"\b(fail\w*|wrong|cause|why|error|regression|defect)\b", text)
    verify = re.search(
        r"\b(verify|verified|verification|assurance|proof|effect|fixed|readback)\b",
        text,
    )

    def first(key):
        rows = bindings[key]["rows"]
        return rows[0] if rows else {}

    empty = [
        bindings[b["binding"]]["name"]
        for b in step["blocks"]
        if not bindings[b["binding"]]["rows"]
    ]
    if missing:
        gaps = (
            "Unavailable here: " + ", ".join(empty) + "."
            if empty
            else "No empty blocks in this step. Source completeness is unknown."
        )
        if run:
            return (
                gaps
                + " Check lane accounting and skipped checks against the frozen plan before release."
            )
        issues = first("triage.1").get("issues") or []
        return gaps + (
            " Runtime flags: " + ", ".join(issues) + "."
            if issues
            else " Check source continuity before linking events."
        )
    if run:
        scope = first("select.0")
        if verify or step["id"] == "verify":
            accepted = first("verify.1").get("accepted")
            verdict = (
                "accepted"
                if accepted is True
                else "rejected"
                if accepted is False
                else "unavailable"
            )
            return f"Bundle verification is {verdict}. Outcome is {scope.get('outcome') or 'pending'} with ceiling {scope.get('level_ceiling') or 'unavailable'}. Bundle integrity alone cannot establish correctness."
        if failure or step["id"] == "diagnose":
            failed = [
                a for a in bindings["diagnose.0"]["rows"] if a.get("state") == "FAILED"
            ]
            if selected and selected.get("assertion_id"):
                return (
                    f"The independent verdict is {selected.get('state', 'unavailable')} "
                    f"({selected.get('reason_code', 'reason unavailable')}). "
                    "Compare the frozen expectation and recorded observation for this assertion in the evidence report."
                )
            if failed:
                a = failed[0]
                return f"The first reported failure is {a.get('assertion_id')} ({a.get('reason_code', 'reason unavailable')}). Inspect its lane evidence before assigning cause."
            return "No failed assertion is available here. Inspect the run state and runner events before assigning cause."
        return "Compare coverage with the frozen plan. Bundle integrity alone cannot establish correctness."
    coverage = first("triage.1")
    if verify or step["id"] == "verify":
        return (
            f"Finding: {coverage.get('finding_status', 'unknown')}. Effect: {coverage.get('effect_status', 'unavailable')}. "
            "A reported effect needs a separately authenticated matching readback."
        )
    if failure:
        if coverage.get("issues"):
            return (
                "The runtime flags "
                + ", ".join(coverage["issues"])
                + ". Reconcile these discrepancies before drawing a causal link."
            )
        if selected and selected.get("result_status"):
            return f"This event reports {selected['result_status']}. Check the matching operation and receipt before inferring cause."
        return "This source cannot establish cause on its own. Compare the parent decision, event time and operation identity."
    return "Inspect the linked source and digest. Confirm effect with a separately authenticated readback."


class Bookmarks:
    """Dedicated review storage, falling back to the existing writes directory or memory."""

    def __init__(self, hub):
        self.hub = hub
        directory = os.environ.get("AGENTIC_OS_VIEWS_DIR", "").strip() or os.environ.get(
            "AGENTIC_OS_WRITES_DIR", ""
        ).strip()
        self.lock = threading.Lock()
        self.db = sqlite3.connect(
            os.path.join(directory, "views.sqlite")
            if directory and os.path.isdir(directory)
            else ":memory:",
            check_same_thread=False,
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS origins(view_id TEXT PRIMARY KEY, owner TEXT, product TEXT,"
            "ref TEXT, kind TEXT, thread TEXT, project TEXT, created INTEGER)"
        )

        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS review_turns("
            "seq INTEGER PRIMARY KEY, view_id TEXT REFERENCES origins(view_id) ON DELETE CASCADE,"
            "revision TEXT, event_id TEXT, turn TEXT, UNIQUE(view_id,event_id))"
        )

    def attach(self, ctx, reply):
        cap = reply.get("tool")
        refs = reply.get("evidence")
        if (
            cap not in (CASE, RUN)
            or not refs
            or not re.fullmatch(REVIEW_CASE_ID if cap == CASE else RUN_ID, refs[0])
        ):
            return
        product = reply["data"]["product"]
        owner = _principal(self.hub, product)
        if not owner:
            return
        vid, thread = uuid.uuid4().hex, uuid.uuid4().hex
        kind = "case" if cap == CASE else "run"
        with self.lock, self.db:
            self.db.execute(
                "DELETE FROM origins WHERE created < ?", (time.time() - 30 * 86400,)
            )
            self.db.execute(
                "INSERT INTO origins VALUES(?,?,?,?,?,?,?,?)",
                (
                    vid,
                    owner,
                    product,
                    refs[0],
                    kind,
                    thread,
                    _digest(ctx.get("projectId")),
                    int(time.time()),
                ),
            )
        reply["interactive_view"] = {
            "schema": SCHEMA,
            "view_id": vid,
            "thread_id": thread,
            "kind": kind,
        }

    def read(self, vid, thread, project):
        if not all(
            isinstance(x, str) and re.fullmatch("[0-9a-f]{32}", x)
            for x in (vid, thread)
        ):
            return None
        with self.lock:
            row = self.db.execute(
                "SELECT owner,product,ref,kind FROM origins WHERE view_id=? AND thread=? "
                "AND project=? AND created >= ?",
                (vid, thread, _digest(project), time.time() - 30 * 86400),
            ).fetchone()
        if not row or _principal(self.hub, row[1]) != row[0]:
            return None
        view = _project(ProductTools(self.hub), *row[1:], vid, thread)
        if view and view.get("availability") == "available":
            with self.lock:
                view["conversation"] = [
                    json.loads(row[0])
                    for row in self.db.execute(
                        "SELECT turn FROM review_turns WHERE view_id=? AND revision=? ORDER BY seq DESC LIMIT 12",
                        (vid, view["revision"]),
                    )
                ][::-1]
        return view

    def answer(self, ctx, text):
        # This branch never passes question text to the general tool router.
        ev = ctx["interactive"]
        if (
            not isinstance(ev, dict)
            or ev.get("schema") != SCHEMA
            or ev.get("kind") != "ask_sidekick"
            or not 1 <= len(text.strip()) <= 600
        ):
            return UNAVAILABLE
        if not re.fullmatch(
            "[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", str(ev.get("event_id"))
        ):
            return UNAVAILABLE
        v = self.read(ev.get("view_id"), ev.get("thread_id"), ctx.get("projectId"))
        if not v or v["revision"] != ev.get("expected_revision"):
            return UNAVAILABLE
        step = next((s for s in v["steps"] if s["id"] == ev.get("step_id")), None)
        if not step:
            return UNAVAILABLE
        keys = [b["binding"] for b in step["blocks"]]
        sel = ev.get("selection")
        row = None
        if sel is not None:
            if (
                not isinstance(sel, dict)
                or sel.get("binding") not in keys
                or type(sel.get("index")) is not int
            ):
                return UNAVAILABLE
            rows = v["bindings"][sel["binding"]]["rows"]
            if not 0 <= sel["index"] < len(rows):
                return UNAVAILABLE
            row = rows[sel["index"]]
            details = ", ".join(
                f"{k.replace('_', ' ')} = {value}" for k, value in row.items()
            )
        else:
            details = ", ".join(
                f"{v['bindings'][key]['name']} ({len(v['bindings'][key]['rows'])} available)"
                for key in keys
            )
        caution = _explain(text, v, step, row)
        reply = {
            "text": f"{v['title']} · {step['label']} · {v['origin']['ref']} — {details[:1200]}. {caution}",
            "actions": [],
            "event_id": ev["event_id"],
            "source_revision": v["revision"],
            "step_id": step["id"],
            "interactive_view": {
                "schema": SCHEMA,
                "view_id": v["view_id"],
                "thread_id": v["origin"]["thread_id"],
                "kind": v["origin"]["kind"],
                "step_id": step["id"],
            },
        }

        turn = {"question": text.strip(), "answer": reply["text"], "step_id": step["id"]}
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO review_turns(view_id,revision,event_id,turn) "
                "SELECT view_id,?,?,? FROM origins WHERE view_id=? AND thread=?",
                (v["revision"], ev["event_id"], json.dumps(turn), v["view_id"], v["origin"]["thread_id"]),
            )
            self.db.execute(
                "DELETE FROM review_turns WHERE view_id=? AND seq NOT IN "
                "(SELECT seq FROM review_turns WHERE view_id=? ORDER BY seq DESC LIMIT 12)",
                (v["view_id"], v["view_id"]),
            )
        return reply
