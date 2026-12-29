// aos.interactive-view/v1. Source in redevops-projects, vendored by both standalone consoles.
// Data names a binding. Only the application supplies closures for reads, navigation or questions.
export const schema = "aos.interactive-view/v1";
const kinds = new Set(["status", "source_coverage", "timeline", "assertions", "changes", "evidence", "receipt"]);
const list = value => Array.isArray(value) ? value : [];
const show = value => value == null || value === "" ? "Unavailable" :
  (typeof value === "object" ? JSON.stringify(value) : String(value)).slice(0, 4096);

function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function button(text, fn, cls) {
  const b = node("button", text, cls);
  b.type = "button";
  b.addEventListener("click", fn);
  return b;
}
function facts(record) {
  const dl = node("dl", null, "iv-facts");
  for (const [field, value] of Object.entries(record)) {
    dl.append(node("dt", field.replaceAll("_", " ")), node("dd", show(value)));
  }
  return dl;
}

export function projection(kind, ref, revision, title, status, parts) {
  const bindings = {};
  const steps = parts.map(([id, label, blocks, intents = []]) => ({
    id, label,
    blocks: blocks.map(([type, name, rows, empty], index) => {
      const binding = id + "." + index;
      bindings[binding] = {name, rows: list(rows), empty};
      return {kind: type, binding};
    }),
    inputs: [{id: "filter", kind: "bounded_text"}, {id: "selection", kind: "record_select"}],
    intents
  }));
  return {schema, view_id: kind + "." + ref, origin: {kind, ref}, revision, title, status, steps, bindings, availability: "available"};
}

export function caseView(id, data, mode) {
  const t = data.runtime_timeline;
  const s = data.summary || data;
  const actions = list(data.actions_detail || data.actions).map(a => ({
    request_id: a.request_id, capability: a.capability, state: a.state, digest: a.digest,
    readback: a.verification || a.receipt
  }));
  const findings = list(data.findings).map(f => ({
    finding_id: f.finding_id, claim: f.claim, status: f.status, confidence: f.confidence,
    evidence: f.evidence_refs, next_checks: f.recommended_actions
  }));
  const evidence = list(data.evidence).map(e => ({
    artifact_id: e.artifact_id, kind: e.kind, source: e.source, acquired_at: e.acquired_at, sha256: e.sha256
  }));
  const record = {case_id: id, title: s.title, severity: s.severity, status: s.status, mode, active: data.active};
  return projection("case", id, t?.revision ?? data.case?.known_at ?? s.last_seen ?? id, "Case investigation", s.status, [
    ["triage", "Triage", [["status", "Case", [record]], ["source_coverage", "Evidence quality", t ? [{
      finding: t.finding_status, effect: t.effect_status, issues: t.issues, revision: t.revision
    }] : [], "Runtime history unavailable for this case."]]],
    ["timeline", "Reconstruct", [["timeline", "Runtime events", t?.items, "No linked runtime events available."],
      ["timeline", "Case history", data.history]], t?.next_cursor != null ? ["more"] : []],
    ["investigate", "Investigate", [["evidence", "Evidence", evidence], ["assertions", "Findings", findings]]],
    ["remedy", "Compare remediation", [["changes", "Proposals", actions, "No scoped proposal available."],
      ["changes", "Candidate changes", data.candidates, "No candidate diff supplied."]]],
    ["dispatch", "Dispatch", [["status", "Decisions", actions, "No action proposed."]], actions.length ? ["decide"] : []],
    ["verify", "Verify", [["receipt", "Readback", [{effect: t?.effect_status, replay: data.replay, reported_issues: t?.issues}]],
      ["receipt", "Action receipts", actions]]]
  ]);
}

export function runView(id, data, compare = false) {
  const {run: r, events, evidence: e, verified, target, profile, baseline, problem} = data;
  const scope = {run_id: id, target: r.target_id, kind: target?.kind, profile: r.profile,
    state: r.state, outcome: r.outcome, level: r.level, ceiling: r.level_ceiling, note: r.note};
  const integrity = {accepted: e?.verification?.accepted, assurance: e?.verification?.assurance,
    independent_restatement: e?.independent_restatement, meaning: verified?.meaning, manifest_digest: e?.manifest_digest,
    plan_digest: e?.plan_digest, limits: "Bundle integrity does not establish product correctness."};
  const coverage = [["source_coverage", "Run coverage", e ? [e.accounting || {}, ...list(e.lanes)] : [],
    problem || "No coverage evidence available."], ["assertions", "Assertions", e?.assertions, problem]];
  const rows = baseline ? ["profile", "target_id", "state", "outcome", "level", "level_ceiling", "estimate_digest"]
    .map(field => ({field, baseline: baseline[field], candidate: r[field]})) : [];
  const comparison = ["compare", "Compare runs", [["changes", "Baseline " + (baseline?.id || ""), rows,
    "Select an earlier run of this target and profile to compare."]], ["baseline"]];
  const verify = ["verify", "Verify", [["receipt", "Assurance", [integrity]], ["receipt", "Verifier findings", e?.verification?.findings, problem || "No findings reported."]], e ? ["receipt"] : []];
  const parts = compare ? [comparison, ["coverage", "Coverage", coverage], verify] : [
    ["select", "Target", [["status", "Release scope", [scope]], ["source_coverage", "Installation", profile ? [profile] : []]], ["plan"]],
    ["coverage", "Coverage", coverage],
    ["diagnose", "Diagnose", [["assertions", "Assertion results", e?.assertions, problem], ["timeline", "Runner events", events?.items],
      ["evidence", "Files", e?.files, problem]], ["output"]],
    ["decide", "Decide", [["changes", "Frozen request", [{estimate_digest: r.estimate_digest, approval: r.approval, profile: r.profile, target: r.target_id}]]], ["plan"]],
    ["follow", "Follow run", [["status", "Current state", [scope]], ["timeline", "Runner events", events?.items]], ["origin"]],
    ["verify", "Verify", [...verify[2], ...comparison[2]], [...verify[3], "baseline"]]
  ];
  return projection(compare ? "comparison" : "run", id, e?.manifest_digest || r.estimate_digest || r.state,
    compare ? "Run comparison" : "Release readiness", [r.state, r.outcome].filter(Boolean).join(" · "), parts);
}

export function valid(v) {
  if (!v || v.schema !== schema || !v.view_id || !v.origin?.ref || !v.revision ||
      !Array.isArray(v.steps) || !v.steps.length || v.steps.length > 12 || !v.bindings) return false;
  const ids = new Set();
  for (const s of v.steps) {
    if (!s || !/^[a-z_]{1,30}$/.test(s.id) || ids.has(s.id) || !Array.isArray(s.blocks) ||
        s.blocks.length > 12 || !Array.isArray(s.intents)) return false;
    ids.add(s.id);
    for (const b of s.blocks) {
      if (!b || !kinds.has(b.kind) || !Object.hasOwn(v.bindings, b.binding) ||
          !Array.isArray(v.bindings[b.binding]?.rows)) return false;
    }
  }
  return true;
}

let active;
export function closeWorkspace(source) { if (active && (!source || source === active.opener)) active.close(); }

export function viewCard(label, load, handlers = {}) {
  const opener = button(label, () => open(handlers.initialStep), "iv-card");
  const key = "workflow";
  function open(initial) {
    closeWorkspace();
    const pane = node("dialog", null, "iv-pane");
    pane.setAttribute("aria-label", label);
    const body = node("div", null, "iv-body");
    const back = button("← Back", close, "iv-back");
    const width = button("Widen", () => {
      width.textContent = pane.classList.toggle("iv-wide") ? "Narrow" : "Widen";
    }, "iv-width");
    const top = node("div", null, "iv-tools");
    const refresh = button("Refresh", () => read(stepId));
    top.append(back, width, refresh);
    const resumeKey = "aos.cursor." + location.pathname + "." + handlers.route;
    let cursor;
    if (handlers.route) {
      try { cursor = JSON.parse(localStorage.getItem(resumeKey)); } catch { /* optional */ }
    }
    const rail = node("nav", null, "iv-rail");
    rail.setAttribute("aria-label", "Review steps");
    const heading = node("div", null, "iv-head");
    const wrap = node("div", null, "iv-wrap");
    wrap.append(top, heading, rail, body);
    pane.append(wrap);
    let stepId, revision, token = 0;
    function close() {
      if (!pane.isConnected) return;
      token++;
      if (active?.pane === pane) active = null;
      if (handlers.route && location.pathname === pathname) {
        const u = new URL(location.href);
        u.searchParams.delete(key);
        history.replaceState(history.state, "", u);
      }
      pane.close();
      pane.remove();
      if (opener.isConnected) opener.focus({preventScroll: true});
    }
    const pathname = location.pathname;
    active = {close, pane, opener};
    pane.addEventListener("cancel", e => { e.preventDefault(); close(); });
    document.body.append(pane);
    pane.showModal();
    async function read(id) {
      const mine = ++token;
      refresh.disabled = true;
      body.replaceChildren(node("p", "Reading current evidence…"));
      rail.replaceChildren();
      heading.replaceChildren();
      try {
        const v = await load();
        if (mine !== token) return;
        if (!valid(v) || v.availability !== "available") throw new Error("Unsupported or unavailable view.");
        const changed = revision !== undefined && revision !== v.revision;
        revision = v.revision;
        heading.append(node("small", show(v.status), "iv-status"), node("h2", v.title),
          node("code", v.origin.ref));
        if (changed) heading.append(node("p", "Source revised. Review the latest evidence."));
        for (const s of v.steps) {
          const tab = button(s.label, () => select(s), "iv-tab");
          tab.dataset.step = s.id;
          rail.append(tab);
        }
        function select(s) {
          stepId = s.id;
          function remember(row) {
            cursor = {step: s.id, revision, row};
            if (handlers.route) {
              try { localStorage.setItem(resumeKey, JSON.stringify(cursor)); } catch { /* optional */ }
            }
          }
          if (cursor?.step !== s.id || cursor.revision !== revision) remember(null);
          if (handlers.route) {
            const u = new URL(location.href);
            u.searchParams.set(key, handlers.route + "." + s.id);
            history.replaceState(history.state, "", u);
          }
          for (const tab of rail.children) {
            if (tab.dataset.step === s.id) tab.setAttribute("aria-current", "step");
            else tab.removeAttribute("aria-current");
          }
          body.replaceChildren();
          const title = node("h3", s.label);
          title.tabIndex = -1;
          const filter = node("input");
          filter.type = "search";
          filter.maxLength = 120;
          filter.placeholder = "Filter records…";
          filter.setAttribute("aria-label", "Filter " + s.label);
          const results = node("div");
          const detail = node("div", null, "iv-detail");
          const actions = node("div", null, "iv-actions");
          const ask = node("div", null, "iv-ask");
          body.append(title, filter, results, detail, actions, ask);
          for (const turn of list(v.conversation)) {
            body.append(node("p", "You · " + show(turn.question)), node("p", "Sidekick · " + show(turn.answer)));
          }
          function question(selection) {
            ask.replaceChildren();
            const prompt = node("textarea");
            prompt.maxLength = 600;
            prompt.setAttribute("aria-label", "Question about " + s.label);
            prompt.value = "What evidence supports this " + s.label.toLowerCase() + " assessment?";
            if (!handlers.ask || !s.intents.includes("ask_sidekick") || !crypto.randomUUID) {
              ask.append(node("small", "Sidekick unavailable here. Open this record in your connected Projects conversation."));
              return;
            }
            const send = button("Ask Sidekick", () => {
              if (!prompt.value.trim() || send.disabled) return;
              send.disabled = true;
              const pending = handlers.ask({schema, view_id: v.view_id, expected_revision: v.revision, step_id: s.id,
                selection, event_id: crypto.randomUUID(), question: prompt.value.trim(), kind: "ask_sidekick"});
              if (!pending) { close(); return; }
              send.textContent = "Waiting for Sidekick…";
              Promise.resolve(pending).then(answer => {
                if (!send.isConnected) return;
                if (answer?.interactive_view?.view_id === v.view_id) return read(s.id);
                ask.append(node("p", answer?.text || "Check the conversation for the response."));
              }).catch(() => {
                if (send.isConnected) ask.append(node("p", "Question unavailable. Check access."));
              }).finally(() => {
                send.textContent = "Ask Sidekick";
                send.disabled = false;
              });
            });
            ask.append(prompt, send);
          }
          function render() {
            results.replaceChildren();
            detail.replaceChildren();
            question(null);
            for (const block of s.blocks) {
              const b = v.bindings[block.binding];
              const section = node("section", null, "iv-section");
              section.append(node("h4", b.name));
              let matches = 0;
              for (const [index, value] of b.rows.entries()) {
                if (!JSON.stringify(value).toLowerCase().includes(filter.value.toLowerCase())) continue;
                if (++matches > 100) continue;
                const item = value && typeof value === "object" ? value : {detail: value};
                const record = node("div", null, "iv-record");
                if (b.rows.length > 1 || ["evidence", "assertions", "timeline"].includes(block.kind)) {
                  const name = item.evidence_id || item.assertion_id || item.event_id || item.artifact_id || item.path || item.claim || item.field || item.type || item.lane_id || "Record " + (index + 1);
                  const choose = button(show(name), () => {
                    for (const other of results.querySelectorAll("[aria-pressed]")) other.setAttribute("aria-pressed", "false");
                    choose.setAttribute("aria-pressed", "true");
                    detail.replaceChildren(facts(item));
                    remember({binding: block.binding, index});
                    question(cursor.row);
                    if (handlers.evidence && block.kind === "evidence") {
                      const view = button("View evidence", async () => {
                        view.disabled = true;
                        const preview = node("pre");
                        try {
                          const content = await handlers.evidence(item);
                          if (content instanceof Node) preview.append(content);
                          else preview.textContent = content;
                        } catch { preview.textContent = "Evidence unavailable. Check access or refresh the source."; }
                        if (view.isConnected) view.replaceWith(preview);
                      });
                      detail.append(view);
                      view.click();
                    }
                    detail.scrollIntoView({block:"nearest"});
                  }, "iv-select");
                  choose.setAttribute("aria-pressed", "false");
                  const restoreRow = cursor.row?.binding === block.binding && cursor.row.index === index;
                  record.append(choose, node("small", [item.status, item.verdict, item.result_status, item.state, item.role, item.at].filter(Boolean).join(" · ")));
                  if (restoreRow) choose.click();
                } else record.append(facts(item));
                section.append(record);
              }
              if (!matches) section.append(node("p", b.rows.length ? "No matching records." : b.empty || "No records supplied."));
              if (matches > 100) section.append(node("p", "Showing 100 of " + matches + ". Refine the filter."));
              results.append(section);
            }
          }
          filter.addEventListener("input", render);
          for (const intent of s.intents) {
            const control = Object.hasOwn(handlers.controls || {}, intent) && handlers.controls[intent];
            if (control) { actions.append(control(() => read(s.id))); continue; }
            const action = Object.hasOwn(handlers.actions || {}, intent) && handlers.actions[intent];
            if (action) actions.append(button(action.label, async e => {
              e.currentTarget.disabled = true;
              try {
                if (action.read) { await action.run(); if (pane.isConnected) await read(s.id); }
                else { close(); action.run(); }
              } catch { if (pane.isConnected) actions.append(node("p", "Unable to resolve the selected source. Refresh and try again.")); }
            }));
          }
          render();
          pane.scrollTop = 0;
          title.focus({preventScroll:true});
        }
        select(v.steps.find(s => s.id === id) || v.steps[0]);
      } catch {
        if (mine === token) body.replaceChildren(node("p", "View unavailable. Refresh, check access or return to the source."));
      } finally {
        if (mine === token) refresh.disabled = false;
      }
    }
    read(initial || cursor?.step);
  }
  const route = new URLSearchParams(location.search).get(key);
  if (handlers.route && route?.startsWith(handlers.route + ".")) {
    requestAnimationFrame(() => { if (opener.isConnected) open(route.slice(handlers.route.length + 1)); });
  }
  return opener;
}
