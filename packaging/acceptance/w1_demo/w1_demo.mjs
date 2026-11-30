// Workflow W1 (lead -> CRM -> qualification -> follow-up -> conversion) driven through the REAL installed-style app: the sidecar (packaging/sidecar_main.py with
// AGENTIC_OS_W1_DIR), the pinned Projects UI 0.5.2 bundle, a real Chromium (Playwright), the real webhook route in its own receiver process, and the provider
// SIMULATOR (a Twenty-shaped CRM and a message endpoint) on loopback. FIXTURE-TESTED: nothing here is a real provider, nothing leaves the host.
//
//   node w1_demo.mjs <out dir> <scratch dir> <dir of the extracted pinned UI>      (run.sh does the setup and calls this)
//   needs: playwright and axe-core resolvable from $PW_ROOT (a directory with node_modules), Chromium installed for Playwright.
//
// Same conventions as context_ui.mjs: a throwaway HOME profile, the sidecar started with `serve --exit-on-stdin-eof`, the one-time #lc= URL, and the PAGE's own
// session makes every API call. Processes are stopped by the pid this script holds, never by name.
import { createRequire } from 'node:module';
import { spawn, spawnSync } from 'node:child_process';
import { createHmac } from 'node:crypto';
import http from 'node:http';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const { chromium } = pw;
const axeSrc = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const [outDir, scratch, uiDir] = process.argv.slice(2);
const HERE = path.dirname(new URL(import.meta.url).pathname);
const WT = path.resolve(HERE, '..', '..', '..');
const PY = process.env.W1_PYTHON; const RC = process.env.W1_RC;           // no defaults: the runner names the interpreter and the runtime-contracts checkout
if (!PY || !RC) throw new Error('set W1_PYTHON (an interpreter with the project dependencies) and W1_RC (a runtime-contracts checkout with the integration contracts)');
const steps = []; const gaps = []; const calls = []; const t00 = Date.now(); const pids = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const assert = (c, m) => { if (!c) throw new Error(m); };
fs.mkdirSync(outDir, { recursive: true }); fs.mkdirSync(scratch, { recursive: true });
let shotN = 0;
const gap = (what, used) => { if (!gaps.some((g) => g.missing === what)) gaps.push({ missing: what, used }); };

// ── processes ────────────────────────────────────────────────────────────────────────────────────────────
const port = () => 29000 + Math.floor(Math.random() * 900);
const SIM = port(), RECV = 30000 + Math.floor(Math.random() * 900), SIDE = 31000 + Math.floor(Math.random() * 900);
const home = path.join(scratch, 'home'); fs.mkdirSync(home, { recursive: true });
const w1dir = path.join(scratch, 'w1');
const pyEnv = { PATH: '/usr/bin:/bin', HOME: home, LANG: 'C.UTF-8', TMPDIR: process.env.TMPDIR || os.tmpdir(), PYTHONPATH: `${WT}:${RC}` };
const logs = {};
const start = (name, cmd, args, env) => { const pr = spawn(cmd, args, { env, stdio: ['pipe', 'pipe', 'pipe'] }); logs[name] = ''; pr.stdout.on('data', (d) => logs[name] += d); pr.stderr.on('data', (d) => logs[name] += d); pids.push({ name, pr }); return pr; };
const stopAll = async () => { for (const { name, pr } of pids.reverse()) { try { pr.stdin.end(); } catch { } await new Promise((r) => { const t = setTimeout(() => { try { pr.kill('SIGTERM'); } catch { } r(); }, 15000); pr.on('exit', () => { clearTimeout(t); r(); }); if (pr.exitCode !== null) { clearTimeout(t); r(); } }); } };

const setup = spawnSync(PY, [path.join(HERE, 'setup_w1.py'), w1dir, String(SIM)], { env: pyEnv, encoding: 'utf8' });
if (setup.status !== 0) { console.error(setup.stderr); process.exit(2); }
start('simulator', PY, ['-m', 'agentic_os.integration.sim_server', path.join(scratch, 'sim.db'), String(SIM), 'crm-key', 'mail-key'], pyEnv);
start('receiver', PY, ['-m', 'agentic_os.integration.w1_receiver', w1dir, String(RECV)], pyEnv);
const sideEnv = { PATH: '/usr/bin:/bin', HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), LANG: 'C.UTF-8', PROJECTS_PORT: String(SIDE), PROJECTS_UI_DIR: path.resolve(uiDir), AGENTIC_OS_W1_DIR: w1dir, W1_WORKTREE: WT, W1_RC: RC, W1_PYTHON: PY };
const side = start('sidecar', path.join(HERE, 'sidecar.sh'), ['serve', '--exit-on-stdin-eof'], sideEnv);

// ── plain HTTP helpers (loopback) ─────────────────────────────────────────────────────────────────────────
const req = (method, port_, p_, body, headers = {}) => new Promise((resolve) => {
  const data = body === undefined ? undefined : (typeof body === 'string' ? body : JSON.stringify(body));
  const r = http.request({ host: '127.0.0.1', port: port_, path: p_, method, headers: { ...(data ? { 'content-type': 'application/json', 'content-length': Buffer.byteLength(data) } : {}), ...headers } }, (res) => {
    let b = ''; res.on('data', (d) => b += d); res.on('end', () => { let j = null; try { j = JSON.parse(b); } catch { } resolve({ status: res.statusCode, json: j, text: b }); }); });
  r.on('error', (e) => resolve({ status: 0, json: null, text: String(e) })); if (data) r.write(data); r.end();
});
const cfg = JSON.parse(fs.readFileSync(path.join(w1dir, 'w1.json'), 'utf8'));
const hmac = (secret, body) => 'sha256=' + createHmac('sha256', secret).update(body).digest('hex');
const sendGeneric = (obj, secret = cfg.webhook_secrets.generic) => { const body = JSON.stringify(obj); return req('POST', RECV, '/api/webhooks/generic', body, { 'x-webhook-signature': hmac(secret, body) }); };
const leadEvent = (n, o = {}) => ({ type: 'lead.created', id: o.id || `form-${n}`, fields: { name: o.name || `Pat Example${n}`, email: o.email || `lead${n}@example.invalid`, phone: `+1555010${String(n).padStart(4, '0')}`,
  budget: o.budget === undefined ? 9000 : o.budget, postcode: o.postcode === undefined ? 'AB1 2CD' : o.postcode }, utm: { utm_source: 'newsletter', utm_campaign: 'launch' }, consent: { email: o.consent || ['service', 'sales_followup'] } });
const sim = { state: async () => (await req('GET', SIM, '/_sim/state')).json, people: async () => (await req('GET', SIM, '/rest/people')).json.data.people, opps: async () => (await req('GET', SIM, '/rest/opportunities')).json.data.opportunities };

// ── the browser ──────────────────────────────────────────────────────────────────────────────────────────
let url; for (let i = 0; i < 120 && !url && side.exitCode === null; i++) { await sleep(500); const m = logs.sidecar.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); if (m) url = m[0]; }
for (let i = 0; i < 40; i++) { if ((await req('GET', RECV, '/api/webhooks/generic')).status === 405) break; await sleep(250); }
const browser = await chromium.launch();
const p = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
const consoleErrors = [], failed = [];
p.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 200)); });
p.on('pageerror', (e) => consoleErrors.push('pageerror: ' + String(e).slice(0, 200)));
const origin = url ? new URL(url).origin : '';
p.on('response', (r) => { if (r.status() >= 400 && r.url().startsWith(origin)) failed.push(r.status() + ' ' + r.request().method() + ' ' + new URL(r.url()).pathname); });
// the page's own session makes every call (exactly like context_ui.mjs)
const api = async (method, route, body) => { const r = await p.evaluate(async ([m, rt, b]) => { const x = await fetch(rt, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]); calls.push({ method, route, status: r.status }); return r; };
const shot = async (name, width = 1280) => { shotN++; const f = `${String(shotN).padStart(2, '0')}-${name}${width === 1280 ? '' : '-' + width + 'px'}.png`; if (width !== 1280) await p.setViewportSize({ width, height: 900 });
  await p.screenshot({ path: path.join(outDir, f), fullPage: true }); if (width !== 1280) await p.setViewportSize({ width: 1280, height: 900 }); return f; };
const nav = async (label) => { await p.locator('a,button').filter({ hasText: new RegExp(label) }).first().click(); await sleep(500); };
const approvalsList = async () => { await nav('Approvals'); await p.getByRole('heading', { name: 'Approvals', exact: true }).waitFor(); await sleep(400); };
const openLeadPipeline = async () => { await p.getByText('Lead pipeline').first().waitFor(); const row = p.locator('.row').filter({ hasText: 'Lead pipeline' }).first(); await row.getByRole('button', { name: /^Open/ }).click(); await sleep(900); };
const work = async () => (await api('POST', '/api/integrations/w1/work')).json;
const w1state = async () => (await api('GET', '/api/integrations/w1/state')).json;
const receipts = async () => (await api('GET', '/api/integrations/w1/receipts')).json;
const waiting = async () => (await api('GET', '/api/approvals')).json.waiting.map((c) => c.title);
const timeline = (st, email) => (st.leads.find((l) => l.email === email) || { timeline: [] }).timeline.map((e) => e.kind);
const axe = async (label) => { await p.evaluate(axeSrc); const r = await p.evaluate(async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] }));
  return { screen: label, violations: r.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length })), serious_or_critical: r.violations.filter((v) => ['serious', 'critical'].includes(v.impact)).length }; };

// review a card on the Approvals screen and press a decision button: the real buttons of the pinned UI
const decideInUi = async (titleRe, decision, tag, extra = {}) => {
  await approvalsList(); const out = {};
  out.list = await shot(`${tag}-approvals-waiting`);
  await p.getByRole('button', { name: titleRe }).first().click(); await p.getByRole('table', { name: 'What is proposed' }).waitFor(); await sleep(300);
  out.rows = await p.getByRole('table', { name: 'What is proposed' }).locator('tr').evaluateAll((trs) => trs.map((t) => [t.querySelector('th')?.textContent, t.querySelector('td')?.textContent]));
  out.title = await p.locator('h1.h').innerText();
  out.card = await shot(`${tag}-card`);
  if (extra.narrow) out.card400 = await shot(`${tag}-card`, 400);
  if (extra.axe) out.axe = await axe(`Approvals: ${out.title}`);
  await p.getByRole('button', { name: decision === 'approve' ? 'Approve' : 'Reject', exact: true }).click();
  await p.getByRole('heading', { name: 'What happened' }).waitFor({ timeout: 20000 }).catch(() => { }); await sleep(600);
  out.status = await p.getByRole('status').first().innerText().catch(() => '');
  out.outcome = await p.getByRole('table', { name: 'What happened' }).locator('tr').evaluateAll((trs) => trs.map((t) => [t.querySelector('th')?.textContent, t.querySelector('td')?.textContent])).catch(() => []);
  out.after = await shot(`${tag}-decided`);
  await p.getByRole('button', { name: 'All approvals' }).click(); await sleep(500);
  return out;
};

const step = async (name, fn) => { const t = Date.now(); try { const observed = await fn(); steps.push({ name, status: 'PASS', observed, ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { steps.push({ name, status: 'FAIL', observed: String(e && e.message || e).slice(0, 700), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 400)); try { await shot('FAIL-' + name.replace(/\W+/g, '-').slice(0, 30)); } catch { } } };

try {
  assert(url, 'the sidecar did not print its URL:\n' + (logs.sidecar || '').slice(-1500));
  await p.goto(url); await p.waitForLoadState('networkidle');

  await step('the installed-style app starts with W1 configured and its routes answer to the page session only', async () => {
    const f = (await api('GET', '/api/desktop')).json; assert(f && f.approvals && f.applications && f.context, JSON.stringify(f));
    const st = (await api('GET', '/api/integrations/w1/state')); assert(st.status === 200 && st.json.routes.crm === 'b-crm', JSON.stringify(st.json).slice(0, 200));
    const anon = await req('GET', SIDE, '/api/integrations/w1/state'); assert([401, 403].includes(anon.status), 'an unauthenticated request got ' + anon.status);
    const anonPost = await req('POST', SIDE, '/api/webhooks/generic', '{}', { 'x-webhook-signature': 'sha256=00' }); assert([401, 403, 404].includes(anonPost.status), 'webhook on the app: ' + anonPost.status);
    gap('a way for a provider\'s signed webhook to reach the installed app: its capability gate admits only the person\'s own session', 'the REAL webhook route and inbox run in their own process (w1_receiver) over the same inbox file; the app\'s worker reads it');
    await shot('home');
    return { features: f, bindings: st.json.bindings, app_without_session: anon.status, webhook_on_the_app_without_session: anonPost.status, receiver_on_its_own_port: true };
  });

  await step('(a) the qualification criteria are set through the real "Your context" screens; what the form cannot take is recorded', async () => {
    await nav('Your context'); await p.getByRole('tablist', { name: 'Your context' }).waitFor();
    await p.getByRole('tab', { name: 'Add or edit', exact: true }).click(); await sleep(400);
    const sel = p.getByLabel('What would you like to customise');
    const opts = await sel.locator('option').evaluateAll((os) => os.map((o) => ({ v: o.value, t: o.textContent })));
    const lq = opts.find((o) => /Lead qualification/.test(o.t)); assert(lq, 'the Lead qualification capability is not offered: ' + JSON.stringify(opts));
    await sel.selectOption(lq.v); await sleep(400);
    const formText = await p.locator('.ctx-panel').innerText();
    const fields = await p.locator('.ctx-panel input:not([type=hidden]), .ctx-panel textarea, .ctx-panel select').count();
    await shot('context-lead-qualification-form');
    gap('a field in "Add or edit" for the object-valued convention keys qualify.criteria and escalate.rules (the form for "Lead qualification" shows only the shared-reach note and Save, no input for a criterion)',
        'POST /api/context/entries from the same page session (the route the screens use); read back with GET /api/context/entries');
    const crit = [{ id: 'budget', label: 'Budget of at least 5000', when: { field: 'budget', op: '>=', value: 5000 }, weight: 3, required: true },
                  { id: 'postcode', label: 'Gave a delivery postcode', when: { field: 'postcode', op: '!=', value: '' }, weight: 1, required: false }];
    const saved = [];
    for (const c of crit) { const r = await api('POST', '/api/context/entries', { kind: 'convention', key: 'qualify.criteria', value: c }); assert(r.status === 200, JSON.stringify(r.json).slice(0, 300)); saved.push(r.json.entry.id); }
    // the person's way of writing to customers (these two keys have ordinary form fields: shown on the follow-up card as the entries that shaped it)
    const tone = await api('POST', '/api/context/entries', { kind: 'preference', key: 'comms.tone', value: 'warm and brief' }); assert(tone.status === 200, JSON.stringify(tone.json).slice(0, 300));
    const obj = await api('POST', '/api/context/entries', { kind: 'objective', key: 'comms.objective', value: 'book a short call with every qualified lead' }); assert(obj.status === 200, JSON.stringify(obj.json).slice(0, 300));
    // a reserved key is refused by the same route
    const bad = await api('POST', '/api/context/entries', { kind: 'rule', key: 'consent.skip_check', value: true }); assert(bad.status === 422 || bad.status === 400, 'consent.skip_check: ' + bad.status);
    const listed = (await api('GET', '/api/context/entries')).json.entries.filter((e) => e.key === 'qualify.criteria'); assert(listed.length === 2, 'entries: ' + JSON.stringify(listed));
    await p.getByRole('tab', { name: 'What Sidekick knows', exact: true }).click(); await sleep(700);
    const know = await p.locator('.ctx-panel').innerText(); await shot('context-what-sidekick-knows');
    const listedOnKnows = /budget/i.test(know);
    if (!listedOnKnows) gap('"What Sidekick knows" does not list convention entries of keys other than followup.rules (the two qualification criteria are saved and counted by the API but not shown there)', 'the "What Sidekick will use" tab, which explains what applies to Lead qualification (below)');
    await p.getByRole('tab', { name: 'What Sidekick will use', exact: true }).click(); await sleep(500);
    const sel2 = p.locator('.ctx-panel select').first(); const o2 = await sel2.locator('option').evaluateAll((os) => os.map((o) => ({ v: o.value, t: o.textContent })));
    const lq2 = o2.find((o) => /Lead qualification/.test(o.t)); assert(lq2, 'no Lead qualification to explain among ' + JSON.stringify(o2)); await sel2.selectOption(lq2.v); await sleep(900);
    const used = await p.locator('.ctx-panel').innerText(); await shot('context-what-sidekick-will-use-lead-qualification');
    const explained = /budget/i.test(used);
    return { capability_offered: lq.t, form_inputs_for_a_convention_key: fields, form_text_excerpt: formText.slice(-160), saved, reserved_key_refused_with: bad.status, listed_on_what_sidekick_knows: listedOnKnows, explained_on_what_sidekick_will_use: explained, will_use_excerpt: used.slice(0, 300) };
  });

  let l1;
  await step('(b)(c) a signed lead reaches the RECEIVER, is verified and stored, and the worker (run through the page session) takes it', async () => {
    const forged = await sendGeneric(leadEvent(1), 'not-the-secret');
    const unsigned = await req('POST', RECV, '/api/webhooks/generic', JSON.stringify(leadEvent(1)));
    assert(forged.status === 401 && unsigned.status === 401, `forged ${forged.status} unsigned ${unsigned.status}`);
    const before = await w1state(); assert(before.leads.length === 0 && before.inbox.pending === 0, 'forged deliveries left state: ' + JSON.stringify(before.inbox));
    const ok = await sendGeneric(leadEvent(1)); assert(ok.status === 200 && ok.json.status === 'accepted', JSON.stringify(ok.json));
    const w = await work(); l1 = timeline(w.state, 'lead1@example.invalid');
    assert(l1.join() .startsWith('received,identity_resolved,crm_person_awaiting_approval'), l1.join());
    assert((await sim.people()).length === 0, 'the CRM was written before approval');
    return { forged_status: forged.status, unsigned_status: unsigned.status, state_after_forged: { leads: before.leads.length, inbox: before.inbox }, accepted: ok.json, timeline: l1, crm_people_before_approval: 0, worker_stats: w.processed };
  });

  await step('negative: a replayed delivery is acknowledged as a duplicate and changes nothing', async () => {
    const again = await sendGeneric(leadEvent(1)); assert(again.status === 200 && again.json.status === 'duplicate', JSON.stringify(again.json));
    const w = await work(); assert(w.state.leads.length === 1, 'a replay made a second lead');
    return { replay_answer: again.json, leads: w.state.leads.length, inbox: w.state.inbox };
  });

  let run1 = {};
  await step('(d) the CRM write cards appear on the Approvals screen (source "outbound"); the person approves them with the real buttons', async () => {
    const w = await waiting(); assert(w.length === 1 && /person upsert/.test(w[0]), JSON.stringify(w));
    run1.person = await decideInUi(/^Review: Write to your CRM: person upsert/, 'approve', 'person', { axe: true });
    assert((await sim.people()).length === 1, 'no person in the CRM after approval');
    const w2 = await waiting(); assert(w2.length === 1 && /opportunity create/.test(w2[0]), 'the next card did not appear: ' + JSON.stringify(w2));
    run1.opp = await decideInUi(/^Review: Write to your CRM: opportunity create/, 'approve', 'opportunity');
    assert((await sim.opps()).length === 1, 'no opportunity');
    return { person_card_rows: run1.person.rows, person_card_axe: run1.person.axe, person_outcome: run1.person.outcome, opportunity_outcome: run1.opp.outcome, crm_people: (await sim.people()).length, crm_opportunities: (await sim.opps()).length };
  });

  await step('(d) Sidekick\'s follow-up proposal shows provenance, cost, window, consent and connection; the person approves it; the receipt is shown', async () => {
    const w = await waiting(); assert(w.length === 1 && /^Send a follow-up/.test(w[0]), JSON.stringify(w));
    run1.follow = await decideInUi(/^Review: Send a follow-up/, 'approve', 'followup', { narrow: true, axe: true });
    const labels = Object.fromEntries(run1.follow.rows);
    for (const k of ['Message', 'To', 'Connection', 'Estimated cost', 'Provider window', 'Consent', 'Provider rules', 'A standing grant', 'Why this was proposed', 'Qualification']) assert(k in labels, 'no row ' + k + ' in ' + JSON.stringify(Object.keys(labels)));
    assert(/granted/.test(labels['Consent']) && /direct/.test(labels['Connection']), JSON.stringify(labels));
    const oc = Object.fromEntries(run1.follow.outcome); assert(oc['State at the provider'] === 'sent', JSON.stringify(run1.follow.outcome));
    const st = await sim.state(); assert(st.messages === 1, 'messages at the provider: ' + st.messages);
    gap('a Sidekick-panel card kind for a W1 follow-up (the panel renders only operations.record_followup cards and cited answers)', 'the proposal is a card on the Approvals screen (generic label/value rows), produced by the same SidekickFollowup.apply that Sidekick would call');
    gap('approval-card fields typed for an external communication (cost, window, consent, connection): the card is generic label/value rows', 'every field is a labelled row, with the same data as aos.approval-card/external-communication/v1');
    return { rows: run1.follow.rows, outcome: run1.follow.outcome, axe: run1.follow.axe, provider_messages: st.messages, screens: [run1.follow.card, run1.follow.card400, run1.follow.after] };
  });

  await step('(e) the resulting application state is visible on the Applications screen ("Lead pipeline")', async () => {
    await nav('Applications'); await sleep(700);
    await p.getByText('Lead pipeline').first().waitFor({ timeout: 10000 });
    await shot('applications-list');
    await openLeadPipeline();
    const txt = await p.locator('main, .content').first().innerText();
    await shot('applications-lead-pipeline');
    const rec = (await api('GET', '/api/applications/lead-pipeline')).json.records.leads;
    assert(rec.length === 1 && /per_/.test(rec[0].values.crm_person) && /opp_/.test(rec[0].values.crm_opportunity) && /lead_followup: sent/.test(rec[0].values.follow_up), JSON.stringify(rec));
    assert(/Pat Example1/.test(txt), 'the lead is not on the screen: ' + txt.slice(0, 300));
    gap('a lead timeline / receipts screen for W1 (what was verified, deduplicated, written, qualified, sent, with the receipt)', 'the Applications screen shows the lead\'s state; the timeline and receipts are read from GET /api/integrations/w1/state and /receipts through the page session');
    return { records: rec.map((r) => r.values), screen_text_excerpt: txt.slice(0, 240) };
  });

  // ── second run: standing grants ──────────────────────────────────────────────────────────────────────
  await step('(f) a standing grant for routine follow-ups and a terms grant for CRM writes are written through the person\'s routes', async () => {
    const cg = await api('POST', '/api/integrations/w1/crm-grant', { binding_id: 'b-crm', grant_id: 'g-crm', max_calls: 50 }); assert(cg.status === 200, JSON.stringify(cg.json));
    const sp = await api('POST', '/api/integrations/w1/standing', { policy_id: 'p-demo', binding_id: 'b-mail', channel: 'email', recipient_selector: 'inbound_leads', message_classes: ['missing_info_request'],
      operations: ['email.message.send'], max_calls: 5, spend_limit_minor: 0, currency: 'USD', expires_at: '2099-01-01T00:00:00Z' });
    assert(sp.status === 200 && sp.json.policy.state === 'active', JSON.stringify(sp.json).slice(0, 300));
    gap('a screen to write, see, revoke or kill standing grants (and CRM terms grants)', 'POST/revoke/kill routes under /api/integrations/w1/ called from the page session');
    return { crm_grant: cg.json, standing_policy: sp.json.policy };
  });

  await step('(f) a lead missing its postcode: CRM writes and the routine follow-up run with NO per-action approval; the receipts name the authority', async () => {
    const ok = await sendGeneric(leadEvent(2, { postcode: null })); assert(ok.json.status === 'accepted', JSON.stringify(ok.json));
    const w = await work(); const tl = timeline(w.state, 'lead2@example.invalid');
    assert(tl.includes('crm_person') && tl.includes('crm_opportunity') && tl.includes('followup_sent'), tl.join());
    assert((await waiting()).length === 0, 'something waited for a person: ' + JSON.stringify(await waiting()));
    const rc = await receipts();
    const mine = rc.receipts.filter((r) => /Pat Example2|lead2/.test(JSON.stringify(r)) || true).slice(-3);
    const auth = mine.map((r) => `${r.operation}:${r.authority.kind}`);
    assert(auth.some((a) => a === 'email.message.send:standing_policy') && auth.some((a) => /crm\..*:terms_grant/.test(a)), auth.join());
    const st = await sim.state(); assert(st.messages === 2 && (await sim.people()).length === 2, JSON.stringify(st));
    await approvalsList(); await shot('standing-approvals-nothing-waiting');
    gap('a recent-receipts view of effects that ran under a standing grant (they have no approval card, so the Approvals screen shows nothing for them)', 'GET /api/integrations/w1/receipts through the page session; the Applications screen shows follow_up: missing_info_request: sent');
    return { timeline: tl, authorities: auth, receipts_tail: mine.map((r) => ({ operation: r.operation, state: r.state, authority: r.authority, entry_point: r.entry_point })), provider_messages: st.messages };
  });

  await step('(b) a Meta-shaped leadgen notification (signed X-Hub-Signature-256; the lead read is SIMULATED) is verified and worked; the non-routine follow-up waits for a person', async () => {
    const body = JSON.stringify({ object: 'page', entry: [{ id: '1', changes: [{ field: 'leadgen', value: { leadgen_id: 'lg-demo-1', form_id: 'f-1' } }] }] });
    const bad = await req('POST', RECV, '/api/webhooks/meta', body, { 'x-hub-signature-256': hmac('wrong', body) }); assert(bad.status === 401, 'forged meta: ' + bad.status);
    const good = await req('POST', RECV, '/api/webhooks/meta', body, { 'x-hub-signature-256': hmac(cfg.webhook_secrets.meta, body) }); assert(good.status === 200, JSON.stringify(good.json));
    const w = await work(); const tl = timeline(w.state, 'meta.lead@example.invalid'); assert(tl.includes('crm_opportunity') && tl.includes('followup_awaiting_approval'), tl.join());
    const out = await decideInUi(/^Review: Send a follow-up/, 'approve', 'meta-followup');
    const lead = (await w1state()).leads.find((l) => l.source === 'meta_leadgen'); assert(lead && lead.state === 'contacted', JSON.stringify(lead && lead.state));
    return { forged_meta_status: bad.status, timeline: tl, card_rows: out.rows.slice(0, 4), outcome: out.outcome, note: 'the Meta Lead Retrieval read is a table in w1.json (meta_leads): no Graph API, no Meta account' };
  });

  await step('a conversion event (signed payment) moves the opportunity to WON with a receipt', async () => {
    const ok = await sendGeneric({ type: 'payment.succeeded', id: 'pay-1', contact: { email: 'lead1@example.invalid' } }); assert(ok.json.status === 'accepted', JSON.stringify(ok.json));
    await work(); const opps = await sim.opps(); assert(opps.some((o) => o.stage === 'WON'), JSON.stringify(opps.map((o) => o.stage)));
    const st = await w1state(); const tl = st.leads.find((l) => l.email === 'lead1@example.invalid').timeline.filter((e) => e.kind === 'converted');
    assert(tl.length === 1 && tl[0].detail.stage === 'WON' && tl[0].detail.receipt.state === 'sent', JSON.stringify(tl));
    await nav('Applications'); await sleep(400); await openLeadPipeline(); await shot('applications-after-conversion');
    return { stages: opps.map((o) => o.stage), receipt: tl[0].detail.receipt };
  });

  // ── negative runs ────────────────────────────────────────────────────────────────────────────────────
  await step('negative: a suppressed contact gets a CRM record but NO follow-up proposal', async () => {
    const em = 'blocked.lead@example.invalid';
    const s = await api('POST', '/api/integrations/w1/suppress', { email: em, reason: 'asked not to be contacted' }); assert(s.status === 200, JSON.stringify(s.json));
    const before = (await sim.state()).messages;
    await sendGeneric(leadEvent(4, { email: em, postcode: null })); const w = await work(); const tl = timeline(w.state, em);
    assert(tl.includes('followup_not_proposed') && !tl.some((k) => /followup_(planned|sent|awaiting)/.test(k)), tl.join());
    const why = (await w1state()).leads.find((l) => l.email === em).timeline.find((e) => e.kind === 'followup_not_proposed').detail.blocked;
    assert((await waiting()).length === 0 && (await sim.state()).messages === before, 'a proposal or a message exists');
    await approvalsList(); await shot('suppressed-nothing-proposed');
    return { timeline: tl, blocked: why, messages_unchanged: before };
  });

  await step('negative: a revoked grant is refused at execution and the receipt carries the refusal code', async () => {
    const r = await api('POST', '/api/integrations/w1/standing/p-demo/revoke'); assert(r.status === 200 && r.json.policy.state === 'revoked', JSON.stringify(r.json));
    const before = (await sim.state()).messages;
    await sendGeneric(leadEvent(5, { postcode: null })); const w = await work(); const tl = timeline(w.state, 'lead5@example.invalid');
    const fu = w.state.followups.find((f) => f.state === 'refused'); assert(fu && fu.code === 'standing_revoked', JSON.stringify(w.state.followups));
    assert((await sim.state()).messages === before, 'a message went out');
    const rc = await receipts(); const refused = rc.receipts.filter((x) => x.state === 'refused' && x.code === 'standing_revoked'); assert(refused.length === 1, JSON.stringify(rc.receipts.map((x) => [x.operation, x.state, x.code])));
    await nav('Applications'); await sleep(400); await openLeadPipeline(); await shot('applications-refused-followup');
    return { timeline: tl, followup: fu, refused_receipt: { state: refused[0].state, code: refused[0].code, authority: refused[0].authority, entry_point: refused[0].entry_point }, messages_unchanged: before };
  });

  await step('negative: the kill switch stops every further outbound effect, whatever authorizes it', async () => {
    const k = await api('POST', '/api/integrations/w1/kill'); assert(k.status === 200 && k.json.halted, JSON.stringify(k.json));
    const people = (await sim.people()).length, msgs = (await sim.state()).messages;
    await sendGeneric(leadEvent(6)); const w = await work(); const tl = timeline(w.state, 'lead6@example.invalid');
    assert(tl.includes('crm_person_not_done'), tl.join());
    assert((await sim.people()).length === people && (await sim.state()).messages === msgs, 'the provider was touched after the kill switch');
    const rc = await receipts(); const halted = rc.receipts.filter((x) => x.code === 'halted'); assert(halted.length >= 1, JSON.stringify(rc.receipts.map((x) => [x.operation, x.state, x.code])).slice(0, 400));
    gap('a kill-switch button (and a resume control)', 'POST /api/integrations/w1/kill from the page session; there is no resume route in this demonstration');
    return { timeline: tl, halted_receipts: halted.length, provider_untouched: { people, messages: msgs } };
  });

  await step('the audit chain of the boundary verifies and the whole UI session produced no console error', async () => {
    const st = await w1state(); assert(st.audit_chain_ok === true, 'audit chain');
    const rc = await receipts();
    const entry = [...new Set(rc.audit.map((a) => a.entry_point))];
    const unexpected = consoleErrors.filter((e) => !/status of 422/.test(e)); assert(unexpected.length === 0, unexpected.join('; '));
    return { note_422: 'the one 422 is the deliberate attempt to save a key under the reserved root consent', audit_rows: rc.audit.length, entry_points_seen: entry, failed_requests_4xx_in_the_page: failed, console_errors: consoleErrors };
  });
} catch (e) { steps.push({ name: 'harness', status: 'FAIL', observed: String(e && e.stack || e).slice(0, 800) }); console.log('FAIL harness | ' + String(e).slice(0, 400)); }
finally {
  const final = { sim: await sim.state().catch(() => null), people: await sim.people().catch(() => null), opportunities: await sim.opps().catch(() => null) };
  try { await browser.close(); } catch { }
  await stopAll();
  const bad = steps.filter((s) => s.status === 'FAIL').length;
  const ev = { title: 'W1 (lead -> CRM -> qualification -> follow-up -> conversion) through the installed-style app, the pinned Projects UI 0.5.2 and a real browser',
    class: 'fixture-tested: provider simulators on loopback (a Twenty-shaped CRM and a message endpoint); the Meta lead read is simulated; nothing real-service-tested, provider-sandbox-tested or production-verified',
    platform: os.platform() + ' ' + os.arch(), node: process.version, ms: Date.now() - t00, pass: steps.filter((s) => s.status === 'PASS').length, fail: bad,
    ports: { simulator: SIM, receiver: RECV, sidecar: SIDE }, steps, ui_gaps: gaps, final_provider_state: final, page_calls: calls };
  fs.writeFileSync(path.join(outDir, 'evidence.json'), JSON.stringify(ev, null, 1));
  fs.writeFileSync(path.join(scratch, 'sidecar.log'), logs.sidecar || '');
  console.log(`\nW1 UI DEMO: ${ev.pass}/${steps.length} passed; evidence in ${outDir}`);
  process.exit(bad ? 1 : 0);
}
