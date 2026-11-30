// Workflow W2 (omnichannel customer communication through Chatwoot) driven through the REAL installed-style app: the sidecar (packaging/sidecar_main.py with
// AGENTIC_OS_W2_DIR), the Projects UI built from the redevops-projects branch that renders the integration contract (the SAME screens W1 uses: Approvals with the typed card,
// Activity, Connections, Your context), a real Chromium (Playwright), the real webhook route in its own receiver process, and a Chatwoot SIMULATOR on loopback.
// FIXTURE-TESTED: nothing here is a real Chatwoot, WhatsApp, Meta or Telegram account; nothing leaves the host. W2 adds NO screen and NO route: every change below is made
// with the screens' own controls, and the few calls the page makes itself stand in for the outside world (a customer writes: a signed POST to the receiver).
//
//   node w2_demo.mjs <out dir> <scratch dir> <dir of the built UI>      (run.sh builds the UI and calls this)
//   needs: playwright and axe-core resolvable from $PW_ROOT (a directory with node_modules), Chromium installed for Playwright, W2_PYTHON and W2_RC.
//
// Processes are stopped by the pid this script holds, never by name.
import { createRequire } from 'node:module';
import { spawn, spawnSync } from 'node:child_process';
import http from 'node:http';
import os from 'node:os'; import fs from 'node:fs'; import path from 'node:path';
const require = createRequire(path.join(process.env.PW_ROOT || process.cwd(), 'x.js'));
let pw; try { pw = require('@playwright/test'); } catch { pw = require('playwright'); }
const { chromium } = pw;
const axeSrc = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const [outDir, scratch, uiDir] = process.argv.slice(2);
const HERE = path.dirname(new URL(import.meta.url).pathname);
const WT = path.resolve(HERE, '..', '..', '..');
const PY = process.env.W2_PYTHON; const RC = process.env.W2_RC;
if (!PY || !RC) throw new Error('set W2_PYTHON (an interpreter with the project dependencies) and W2_RC (a runtime-contracts checkout with the integration contracts)');
const steps = []; const gaps = []; const calls = []; const axeRuns = []; const overflow = []; const pids = []; const t00 = Date.now();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const assert = (c, m) => { if (!c) throw new Error(m); };
fs.mkdirSync(outDir, { recursive: true }); fs.mkdirSync(scratch, { recursive: true });
let shotN = 0;
const gap = (what, used) => { if (!gaps.some((g) => g.missing === what)) gaps.push({ missing: what, used }); };

// ── processes ────────────────────────────────────────────────────────────────────────────────────────────
const port = (lo) => lo + Math.floor(Math.random() * 900);
const CW = port(29000), RECV = port(30000), SIDE = port(31000);
const home = path.join(scratch, 'home'); fs.mkdirSync(home, { recursive: true });
const w2dir = path.join(scratch, 'w2'); const simDb = path.join(scratch, 'chatwoot.db');
const pyEnv = { PATH: '/usr/bin:/bin', HOME: home, LANG: 'C.UTF-8', TMPDIR: process.env.TMPDIR || os.tmpdir(), PYTHONPATH: `${WT}:${RC}` };
const logs = {};
const start = (name, cmd, args, env) => { const pr = spawn(cmd, args, { env, stdio: ['pipe', 'pipe', 'pipe'] }); logs[name] = ''; pr.stdout.on('data', (d) => logs[name] += d); pr.stderr.on('data', (d) => logs[name] += d); pids.push({ name, pr }); return pr; };
const stopAll = async () => { for (const { pr } of pids.reverse()) { try { pr.stdin.end(); } catch { } await new Promise((r) => { const t = setTimeout(() => { try { pr.kill('SIGTERM'); } catch { } r(); }, 15000); pr.on('exit', () => { clearTimeout(t); r(); }); if (pr.exitCode !== null) { clearTimeout(t); r(); } }); } };
const setup = spawnSync(PY, [path.join(HERE, 'setup_w2.py'), w2dir, String(CW)], { env: pyEnv, encoding: 'utf8' });
if (setup.status !== 0) { console.error(setup.stderr); process.exit(2); }
start('chatwoot-simulator', PY, [path.join(HERE, 'sim_server.py'), simDb, String(CW), 'cw-demo-token'], pyEnv);
start('receiver', PY, ['-m', 'agentic_os.integration.w2_receiver', w2dir, String(RECV)], pyEnv);
const sideEnv = { PATH: '/usr/bin:/bin', HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'Local'), APPDATA: path.join(home, 'AppData'), XDG_STATE_HOME: path.join(home, 'state'),
  XDG_DATA_HOME: path.join(home, 'share'), TMPDIR: process.env.TMPDIR || os.tmpdir(), LANG: 'C.UTF-8', PROJECTS_PORT: String(SIDE), PROJECTS_UI_DIR: path.resolve(uiDir), AGENTIC_OS_W2_DIR: w2dir,
  AGENTIC_OS_W2_INTERVAL: '1', W2_WORKTREE: WT, W2_RC: RC, W2_PYTHON: PY };
const side = start('sidecar', path.join(HERE, 'sidecar.sh'), ['serve', '--exit-on-stdin-eof'], sideEnv);

// ── plain HTTP helpers (loopback) and the simulator's controls ───────────────────────────────────────────────
const req = (method, port_, p_, body, headers = {}) => new Promise((resolve) => {
  const data = body === undefined ? undefined : (typeof body === 'string' ? body : JSON.stringify(body));
  const r = http.request({ host: '127.0.0.1', port: port_, path: p_, method, headers: { ...(data ? { 'content-type': 'application/json', 'content-length': Buffer.byteLength(data) } : {}), ...headers } }, (res) => {
    let b = ''; res.on('data', (d) => b += d); res.on('end', () => { let j = null; try { j = JSON.parse(b); } catch { } resolve({ status: res.statusCode, json: j, text: b }); }); });
  r.on('error', (e) => resolve({ status: 0, json: null, text: String(e) })); if (data) r.write(data); r.end();
});
const ctl = (...a) => { const r = spawnSync(PY, [path.join(HERE, 'sim_ctl.py'), simDb, ...a.map(String)], { env: pyEnv, encoding: 'utf8' }); assert(r.status === 0, r.stderr); return JSON.parse(r.stdout); };
const post = (d) => req('POST', RECV, '/api/webhooks/chatwoot', d.body, d.headers);
const customer = async (conv, text, ageHours) => { const out = ctl('say', conv, text, ...(ageHours ? [ageHours] : [])); const rs = []; for (const d of out.deliveries) rs.push(await post(d)); return { deliveries: out.deliveries, answers: rs.map((r) => r.status + ' ' + (r.json && r.json.status)) }; };
const simState = () => ctl('state');
const outgoing = (st, conv, priv) => (st.messages[conv] || []).filter((m) => m.type === 'outgoing' && m.private === priv);
const cfg = JSON.parse(fs.readFileSync(path.join(w2dir, 'w2.json'), 'utf8'));

// ── the browser ──────────────────────────────────────────────────────────────────────────────────────────
let url; for (let i = 0; i < 120 && !url && side.exitCode === null; i++) { await sleep(500); const m = logs.sidecar.match(/https?:\/\/127\.0\.0\.1:\d+\/#lc=[A-Za-z0-9_-]+/); if (m) url = m[0]; }
for (let i = 0; i < 40; i++) { if ((await req('GET', RECV, '/api/webhooks/chatwoot')).status === 405) break; await sleep(250); }
const browser = await chromium.launch();
const p = await (await browser.newContext({ viewport: { width: 1280, height: 900 } })).newPage();
const consoleErrors = [], failed = [];
p.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 200)); });
p.on('pageerror', (e) => consoleErrors.push('pageerror: ' + String(e).slice(0, 200)));
const origin = url ? new URL(url).origin : '';
p.on('response', (r) => { if (r.status() >= 400 && r.url().startsWith(origin)) failed.push(r.status() + ' ' + r.request().method() + ' ' + new URL(r.url()).pathname); });
const api = async (method, route, body) => { const r = await p.evaluate(async ([m, rt, b]) => { const x = await fetch(rt, { method: m, headers: { 'content-type': 'application/json' }, body: b === undefined ? undefined : JSON.stringify(b) });
  let j = null; try { j = await x.json(); } catch { } return { status: x.status, json: j }; }, [method, route, body]); calls.push({ method, route, status: r.status }); return r; };
const V1 = '/api/integrations/v1';
const shot = async (name, width = 1280) => { shotN++; const f = `${String(shotN).padStart(2, '0')}-${name}${width === 1280 ? '' : '-' + width + 'px'}.png`; if (width !== 1280) { await p.setViewportSize({ width, height: 900 }); await sleep(250); }
  await p.screenshot({ path: path.join(outDir, f), fullPage: true });
  if (width !== 1280) { const o = await p.evaluate(() => ({ scroll: document.documentElement.scrollWidth, inner: window.innerWidth })); overflow.push({ screen: name, width, ...o, ok: o.scroll <= o.inner + 1 }); await p.setViewportSize({ width: 1280, height: 900 }); }
  return f; };
const axe = async (label) => { await p.evaluate(axeSrc); const r = await p.evaluate(async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] }));
  const row = { screen: label, violations: r.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length, first: v.nodes[0]?.target?.join(' ') })), serious_or_critical: r.violations.filter((v) => ['serious', 'critical'].includes(v.impact)).length }; axeRuns.push(row); return row; };
const text = async () => (await p.locator('main').innerText()).replace(/\s+/g, ' ');
const nav = async (label) => { await p.locator('nav[aria-label="Primary"]').getByRole('button', { name: new RegExp('^' + label) }).click(); await sleep(500); };
const tab = async (label) => { await p.locator('nav.subnav').getByRole('button', { name: label, exact: true }).click(); await sleep(600); };
const waitUntil = async (fn, what, ms = 25000) => { const t = Date.now(); let last; while (Date.now() - t < ms) { last = await fn(); if (last) return last; await sleep(400); } throw new Error('timed out waiting for: ' + what); };
const waiting = async () => (await api('GET', '/api/approvals')).json.waiting.map((c) => c.title);
const waitTitle = async (re) => waitUntil(async () => (await waiting()).find((t) => re.test(t)), String(re));
const quiet = async (ms = 2500) => { await sleep(ms); };                      // the background worker runs every second: give it a pass
const receipts = async () => (await api('GET', V1 + '/receipts')).json;
const timelineOf = async (n) => { const t = (await api('GET', V1 + '/timelines/conversation')).json; const s = t.items.find((x) => x.id === `1-${n}`); return s ? (await api('GET', V1 + `/timelines/conversation/${s.id}`)).json : null; };
const titles = async (n) => ((await timelineOf(n)) || { events: [] }).events.map((e) => e.title);

// review a card on the Approvals screen and press a decision button: the real buttons of the UI
const approvalsList = async () => { await nav('Approvals'); await tab('Approvals'); await p.getByRole('heading', { name: 'Approvals', exact: true }).waitFor(); await sleep(400); };
const openCard = async (titleRe) => { await approvalsList(); await p.getByRole('button', { name: titleRe }).first().click(); await p.locator('h1.h').waitFor(); await sleep(500);
  const typed = await p.locator('[data-typed="external-communication"]').count();
  if (typed) await p.getByText('The same facts as plain rows').click();                    // the typed card is the first view; the same facts are always also plain rows
  await p.getByRole('table', { name: 'What is proposed' }).waitFor(); await sleep(300); };
const decide = async (decision) => { await p.getByRole('button', { name: decision === 'approve' ? 'Approve' : 'Reject', exact: true }).click(); await sleep(1500); };
const rowsOf = async () => p.getByRole('table', { name: 'What is proposed' }).locator('tr').evaluateAll((trs) => trs.map((t) => [t.querySelector('th')?.textContent, t.querySelector('td')?.textContent]));
const decideCard = async (titleRe, decision, tag, extra = {}) => {
  const out = {}; await openCard(titleRe);
  out.title = await p.locator('h1.h').innerText(); out.rows = await rowsOf(); out.card = await shot(`${tag}-card`);
  if (extra.typed) { out.typed = await p.locator('[data-typed="external-communication"]').innerText(); if (extra.narrow) out.card400 = await shot(`${tag}-card`, 400); }
  if (extra.axe) out.axe = await axe(`Approvals: ${out.title}`);
  if (decision) { await decide(decision); out.decided = await shot(`${tag}-decided`); }
  return out;
};
const label = (rows, k) => (rows.find((r) => r[0] === k) || [])[1];

const step = async (name, fn) => { const t = Date.now(); try { const observed = await fn(); steps.push({ name, status: 'PASS', observed, ms: Date.now() - t }); console.log('PASS  ' + name); }
  catch (e) { steps.push({ name, status: 'FAIL', observed: String(e && e.message || e).slice(0, 700), ms: Date.now() - t }); console.log('FAIL  ' + name + '  | ' + String(e && e.message || e).slice(0, 400)); try { shot('FAIL-' + name.replace(/\W+/g, '-').slice(0, 30)); } catch { } } };

let c1, c2, c3, c4, c5, c6, c7;
try {
  assert(url, 'the sidecar did not print its URL:\n' + (logs.sidecar || '').slice(-1500));
  await p.goto(url); await p.waitForLoadState('networkidle');

  await step('the installed-style app starts with W2 configured; the generic integration screens are offered because it says it has them, and every route answers to the page session only', async () => {
    const f = (await api('GET', '/api/desktop')).json; assert(f && f.integrations === true, JSON.stringify(f));
    const d = (await api('GET', V1 + '/descriptors')).json; assert(d.schema === 'aos.integration-ui/v1' && d.roles.some((r) => r.id === 'chat.inbox') && d.timelines.some((t) => t.kind === 'conversation'), JSON.stringify(d.roles));
    const anon = await req('GET', SIDE, V1 + '/descriptors'); assert([401, 403].includes(anon.status), 'an unauthenticated request got ' + anon.status);
    const anonHook = await req('POST', SIDE, '/api/webhooks/chatwoot', '{}', { 'x-chatwoot-signature': 'sha256=00' }); assert([401, 403, 404].includes(anonHook.status), 'webhook on the app: ' + anonHook.status);
    gap('a way for a provider\'s signed webhook to reach the installed app: its capability gate admits only the person\'s own session', 'the REAL webhook route and inbox run in their own process (w2_receiver) over the same inbox file; the app\'s worker reads it (a deployment without a tunnel needs a receiver the person can point one at)');
    await approvalsList(); await shot('home-approvals');
    return { integrations: f.integrations, roles: d.roles.map((r) => r.id), capabilities: d.capabilities.filter((c) => /support|comms/.test(c.id)).map((c) => c.id), channels: d.channels.map((c) => c.id), timelines: d.timelines, anonymous_read: anon.status, webhook_on_the_app_without_session: anonHook.status };
  });

  await step('connections: the inbox is described by what it is, in any of the three modes with none preferred; the credential is present and never shown', async () => {
    await nav('Connections'); await tab('Other services'); await p.getByRole('tab', { name: 'Your connections' }).waitFor(); await sleep(600);
    const t = await text(); assert(/chatwoot/i.test(t) && /a server you run/i.test(t) && /Your own account/i.test(t), t.slice(0, 500));
    assert(/Setup needed/.test(t), 'a connection with no connectivity check must not look ready: ' + t.slice(0, 400));
    const page = await p.content(); assert(!page.includes('cw-demo-token'), 'the credential is in the page');
    await shot('connections-inbox'); const a = await axe('Connections');
    gap('a connectivity check for Chatwoot (the product has none registered: every connection says "Setup needed" and the page cannot confirm the token works)', 'the connection card says so in words; the real-service tier is what confirms a token and the webhook secret');
    return { text: t.slice(0, 400), axe: a };
  });

  await step('your context: an escalation rule and a tone are entered with the screens\' own forms and are the entries a draft will show', async () => {
    await nav('Your context'); await p.getByRole('tablist', { name: 'Your context' }).waitFor(); await p.getByRole('tab', { name: 'Add or edit', exact: true }).click(); await sleep(500);
    const form = p.getByRole('form', { name: 'Add a setting with several parts' }); await form.waitFor();
    const options = await form.getByLabel('What to set').locator('option').evaluateAll((os) => os.map((o) => o.textContent));
    const hasRule = options.find((o) => /hand|escalat|person/i.test(o || ''));
    let viaScreen = false;
    if (hasRule) { try { await form.getByLabel('What to set').selectOption({ label: hasRule }); await sleep(400); await shot('context-escalation-form'); viaScreen = true; } catch { } }
    if (!viaScreen) gap('a form for the escalation rule key (escalate.rules) among "a setting with several parts"', 'POST /api/context/entries from the same page session (the route the screens use)');
    const rule = { id: 'refunds', when: { field: 'text', op: 'contains', value: 'refund' }, then: { owner: 'maria', channel: 'inbox' } };
    const v = await api('POST', V1 + '/context-schemas/validate', { key: 'escalate.rules', value: rule }); assert(v.json.ok === true, JSON.stringify(v.json));
    const saved = await api('POST', '/api/context/entries', { kind: 'convention', key: 'escalate.rules', value: rule }); assert(saved.status === 200, JSON.stringify(saved.json).slice(0, 300));
    const tone = await api('POST', '/api/context/entries', { kind: 'preference', key: 'comms.tone', value: 'warm and brief' }); assert(tone.status === 200, JSON.stringify(tone.json).slice(0, 300));
    await p.getByRole('tab', { name: 'What Sidekick knows', exact: true }).click(); await sleep(700); const knows = await text(); await shot('context-what-sidekick-knows');
    return { options_offered: options, escalation_rule_via_the_screens_form: viaScreen, rule_saved: saved.json.entry && saved.json.entry.id, listed_in_words: /refund/i.test(knows) };
  });

  await step('a customer writes on WhatsApp: forged, unsigned and stale deliveries are refused with no state; the signed one is accepted and a PRIVATE draft note waits for the person', async () => {
    c1 = ctl('open', 'whatsapp', 'Pat Example', '+15550100001').conversation;
    const out = ctl('say', c1, 'Hello, is the shop open on Sunday?'); const d = out.deliveries[0];
    const forged = await req('POST', RECV, '/api/webhooks/chatwoot', d.body, { ...d.headers, 'x-chatwoot-signature': 'sha256=' + '0'.repeat(64) });
    const unsigned = await req('POST', RECV, '/api/webhooks/chatwoot', d.body, { 'content-type': 'application/json' });
    const stale = await req('POST', RECV, '/api/webhooks/chatwoot', d.body, { ...d.headers, 'x-chatwoot-timestamp': String(Math.floor(Date.now() / 1000) - 3600) });
    assert(forged.status === 401 && unsigned.status === 401 && stale.status === 401, `forged ${forged.status} unsigned ${unsigned.status} stale ${stale.status}`);
    await quiet(); assert((await waiting()).length === 0, 'a refused delivery left something waiting');
    const ok = await post(d); assert(ok.status === 200 && ok.json.status === 'accepted', JSON.stringify(ok.json));
    const dup = await post(d); assert(dup.status === 200 && dup.json.status === 'duplicate', 'replay: ' + JSON.stringify(dup.json));
    const t = await waitTitle(/private draft note/); const st = simState();
    assert(outgoing(st, c1, false).length === 0 && outgoing(st, c1, true).length === 0, 'something reached the inbox before approval');
    return { forged: forged.status, unsigned: unsigned.status, stale: stale.status, accepted: ok.json, replayed: dup.json, waiting_card: t, inbox_before_approval: { customer_messages: 0, notes: 0 } };
  });

  await step('the person approves the draft note on the Approvals screen; then the REPLY waits as a typed card: masked recipient, the window, consent, cost and what allows it', async () => {
    const note = await decideCard(/Review: Write a private draft note/, 'approve', 'note');
    assert(/Private note/.test(note.rows.map((r) => r[0]).join('|')), JSON.stringify(note.rows.map((r) => r[0])));
    await waitTitle(/Send a reply to Pat Example/);
    const st1 = simState(); assert(outgoing(st1, c1, true).length === 1 && outgoing(st1, c1, false).length === 0, 'after the note: ' + JSON.stringify(st1.messages[c1]));
    const card = await decideCard(/Review: Send a reply to Pat Example/, null, 'reply', { typed: true, narrow: true, axe: true });
    for (const w of ['What it says', 'To', 'By', 'When it goes', 'What it costs', 'Their consent', "The provider's rules", 'What allows this']) assert(card.typed.toLowerCase().includes(w.toLowerCase()), 'missing ' + w + ' in ' + card.typed.slice(0, 300));
    assert(/\+\d{4}…\d{4}/.test(card.typed) && !/15550100001/.test(card.typed), 'recipient not masked: ' + card.typed.slice(0, 200));
    assert(/Inside the 24-hour reply window/.test(card.typed) && /Their consent[\s\S]*Yes/.test(card.typed) && /Your approval of this message only/.test(card.typed), card.typed);
    const rows = card.rows; for (const k of ['Message', 'To', 'Channel', 'Connection', 'Estimated cost', 'Provider window', 'Consent', 'Provider rules', 'What they wrote', 'Written by', 'Why it reads this way']) assert(rows.some((r) => r[0] === k), 'no row ' + k);
    assert(/warm and brief/.test(label(rows, 'Why it reads this way') || ''), 'the entry that shaped the draft is not shown: ' + label(rows, 'Why it reads this way'));
    gap('the typed card has no place for the conversation (what the customer wrote) and the draft\'s provenance (a fixed template or a model\'s reading): they are plain rows', 'the same facts are rows of the card ("What they wrote", "Written by", "Why it reads this way") and typed fields conversation and draft in the JSON');
    await decide('approve');
    await waitUntil(async () => outgoing(simState(), c1, false).length === 1, 'the reply at the inbox');
    const st = simState();
    return { note_rows: note.rows.map((r) => r[0]), reply_rows: rows, typed_card: card.typed.replace(/\s+/g, ' ').slice(0, 900), axe: card.axe, inbox: st.messages[c1], shots: [card.card, card.card400] };
  });

  await step('Activity shows both effects as receipts and the conversation as a timeline in words, with the recipient masked', async () => {
    await nav('Activity'); await tab('Sent and done'); await sleep(900);
    const list = await text(); assert(/Message to \+1/.test(list) || /Message to/.test(list), list.slice(0, 400));
    await shot('receipts-list'); await axe('Receipts');
    const rc = await receipts(); assert(rc.counts.sent === 2, JSON.stringify(rc.counts));
    await p.getByRole('tab', { name: 'What happened to each one' }).click(); await sleep(600);
    await p.getByRole('button', { name: /Open what happened to Pat Example/ }).click(); await p.getByText('The customer wrote').waitFor(); await sleep(400);
    const t = await text(); assert(/The reply was sent/.test(t) && /private note/i.test(t), t.slice(0, 600));
    assert(!/15550100001/.test(await p.content()), 'a full number is on the page');
    await shot('timeline-conversation'); const a = await axe('A timeline');
    return { counts: rc.counts, operations: rc.items.map((r) => r.operation), timeline: await titles(c1), axe: a };
  });

  await step('the customer\'s message is 25 hours old by the time anyone looks: the window has closed, the card says so and offers no Approve', async () => {
    c2 = ctl('open', 'whatsapp', 'Sam Example', '+15550100002').conversation;
    await customer(c2, 'Could you call me back?', 25);
    await waitTitle(/private draft note/); await decideCard(/Review: Write a private draft note/, 'approve', 'late-note');
    await waitTitle(/Send a reply to Sam Example/);
    const card = await decideCard(/Review: Send a reply to Sam Example/, null, 'late-reply', { typed: true });
    assert(/Outside the provider's reply window/.test(card.typed) && /Needs an approved template/.test(card.typed), card.typed);
    const approveButtons = await p.getByRole('button', { name: 'Approve', exact: true }).count(); assert(approveButtons === 0, 'Approve is offered for a message that cannot go');
    await shot('late-reply-blocked');
    await p.getByRole('button', { name: 'Reject', exact: true }).click(); await sleep(1200);
    assert(outgoing(simState(), c2, false).length === 0, 'a free-form message went outside the window');
    return { typed: card.typed.replace(/\s+/g, ' ').slice(0, 700), approve_offered: approveButtons, customer_messages_sent: 0 };
  });

  await step('STOP: the opt-out is recorded before anything else, nothing is drafted, and a later message from that contact is a person\'s decision, not a draft', async () => {
    c3 = ctl('open', 'whatsapp', 'Lee Example', '+15550100003').conversation;
    const before = (await waiting()).length;
    await customer(c3, 'STOP'); await quiet(3000);
    assert((await waiting()).length === before, 'STOP left a card: ' + JSON.stringify(await waiting()));
    const ti = await titles(c3); assert(ti[0] === 'They asked not to be contacted: nothing more will be sent', JSON.stringify(ti));
    await customer(c3, 'Hello again, a question about my order'); await waitTitle(/private draft note/);
    const w = await waiting(); assert(!w.some((t) => /Send a reply to Lee/.test(t)), 'a reply was drafted for a contact who opted out: ' + JSON.stringify(w));
    const note = await decideCard(/Review: Write a private draft note for Lee/, null, 'stop-note'); const body = label(note.rows, 'Private note (agents only, the customer never sees it)') || '';
    assert(/Needs a person/.test(body) && /asked not to be contacted/.test(body), body);
    await decide('approve'); await quiet(2000);
    const st = simState(); assert(outgoing(st, c3, false).length === 0, 'something was sent to a contact who opted out');
    await nav('Activity'); await tab('Sent and done'); await p.getByRole('tab', { name: 'What happened to each one' }).click(); await sleep(600);
    await p.getByRole('button', { name: /Open what happened to Lee Example/ }).click(); await p.getByText('They asked not to be contacted').waitFor(); await shot('timeline-opted-out');
    return { timeline: await titles(c3), customer_messages_sent: 0, note_for_the_person: body };
  });

  await step('an escalation rule of the person\'s routes a refund request to the named owner: no reply is drafted; the note and the assignment are approved on the screen', async () => {
    c4 = ctl('open', 'telegram', 'Ria Example', 'ria@example.invalid', '4004').conversation;
    await customer(c4, 'I want a REFUND for my last order'); await waitTitle(/private draft note for Ria/);
    await decideCard(/Review: Write a private draft note for Ria/, 'approve', 'escalation-note');
    const a = await waitTitle(/Hand Ria Example's conversation to maria/);
    const card = await decideCard(/Review: Hand Ria Example/, 'approve', 'escalation-assign'); await quiet(2000);
    const st = simState(); assert(st.conversations[c4].assignee_id === 12, JSON.stringify(st.conversations[c4])); assert(outgoing(st, c4, false).length === 0, 'a reply was sent');
    assert(!(await waiting()).some((t) => /Send a reply to Ria/.test(t)), 'a reply was drafted for an escalated conversation');
    return { assign_card: a, rows: card.rows, assignee_at_the_inbox: st.conversations[c4].assignee_id, timeline: await titles(c4) };
  });

  await step('the person allows routine acknowledgements and private notes on their own, from the generic "Allowed on its own" screen', async () => {
    const ds = (await api('GET', V1 + '/descriptors')).json; const authorities = ds.providers.find((x) => x.id === 'chatwoot').authorities; assert(authorities.includes('terms_grant') && authorities.includes('standing_policy'), JSON.stringify(authorities));
    // the pinned screen offers "Make changes to my records" only for connections whose provider has NO channel (it guesses from the channels): Chatwoot has channels AND records, so the
    // allowance for private notes is written through the generic route from the page session; the descriptor now says (providers[].authorities) what a screen should offer
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(500);
    await p.getByRole('button', { name: 'Allow something new' }).click(); const probe = p.getByRole('form', { name: 'Allow something new' }); await probe.waitFor(); await sleep(500);
    await probe.getByRole('radio', { name: /Make changes to my records/ }).check(); await sleep(700);
    const noConn = /There is no connection for this yet/.test(await probe.innerText()); await shot('permissions-records-form-offers-no-inbox-connection'); await probe.getByRole('button', { name: 'Cancel' }).click(); await sleep(400);
    gap('the "Make changes to my records" form offers only connections whose provider has no channel (Permissions.tsx filters on providers[].channels), so an inbox that is both a messaging provider and a place records live (Chatwoot: private notes, assignments) can be given no allowance from the screen; read the new descriptor field providers[].authorities instead', 'POST /api/integrations/v1/policies {authority: terms_grant} from the page session; the form server-side lists exactly support.note.create and support.conversation.assign (a status change is never offered: a person approves each)');
    const g = await api('POST', V1 + '/policies', { authority: 'terms_grant', policy_id: 'g-inbox-notes', binding_id: 'b-inbox', operations: ['support.note.create', 'support.conversation.assign'], max_calls: 20, spend_limit_minor: 0, currency: 'USD', expires_at: '2099-01-01T00:00:00Z' });
    assert(g.status === 201, JSON.stringify(g.json).slice(0, 300));
    const noStatus = await api('POST', V1 + '/policies', { authority: 'terms_grant', binding_id: 'b-inbox', operations: ['support.conversation.set_status'], max_calls: 1, spend_limit_minor: 0, currency: 'USD', expires_at: '2099-01-01T00:00:00Z' });
    assert(noStatus.status === 422, 'an allowance for a status change was accepted: ' + noStatus.status);
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(700);
    const grant = await text(); assert(/Write a private note in your inbox/.test(grant) || /changes/.test(grant), grant.slice(0, 400)); await shot('permissions-notes-allowance-listed');
    await nav('Approvals'); await tab('Allowed on its own');
    await p.getByRole('button', { name: 'Allow something new' }).click(); await sleep(600);
    const f2 = p.getByRole('form', { name: 'Allow something new' }); await f2.waitFor();
    await f2.getByRole('radio', { name: /Send routine messages/ }).check(); await sleep(600);
    await f2.getByLabel(/Through which connection/).selectOption({ index: Math.max(0, (await f2.getByLabel(/Through which connection/).locator('option').allInnerTexts()).findIndex((c) => /self-hosted|server you run|Chatwoot/i.test(c)) || 0) }); await sleep(700);
    await f2.getByLabel(/^Channel/).selectOption('whatsapp'); await f2.getByLabel(/Who it may write to/).selectOption('support_contacts');
    await f2.getByLabel(/Confirming we got their message/).check(); await f2.getByLabel(/Send a chat message/).check(); await f2.getByLabel(/Most messages in total/).fill('5');
    const never = /Always needs you, so it cannot be chosen here/.test(await f2.innerText()); await shot('permissions-messages-form'); const a = await axe('Allow something new');
    await f2.getByRole('button', { name: 'Allow this' }).click(); await p.getByText('This permission').waitFor(); await sleep(500);
    const pol = (await api('GET', V1 + '/policies')).json; assert(pol.items.length === 2 && pol.items.every((x) => x.state === 'active'), JSON.stringify(pol.items.map((x) => [x.policy_id, x.state])));
    await shot('permissions-messages-detail');
    return { records_form_offers_the_inbox: !noConn, never_automatic_named_beside_the_choice: never, policies: pol.items.map((x) => ({ authority: x.authority, state: x.state, limit: x.limits.max_calls })), axe: a };
  });

  await step('a new WhatsApp message under those permissions: the private note and the acknowledgement go with NO card, and the receipts name the authority', async () => {
    c5 = ctl('open', 'whatsapp', 'Kim Example', '+15550100005').conversation;
    await customer(c5, 'Hi there'); await waitUntil(async () => outgoing(simState(), c5, false).length === 1, 'the acknowledgement at the inbox');
    assert((await waiting()).length === 0, 'something waited for a person although it was allowed: ' + JSON.stringify(await waiting()));
    const st = simState(); assert(outgoing(st, c5, true).length === 1, 'no private note');
    const rc = await receipts(); const mine = rc.items.filter((r) => r.recipient && r.operation === 'chat.message.send' && r.authority.kind === 'standing_policy');
    assert(mine.length === 1 && rc.items.some((r) => r.operation === 'support.note.create' && r.authority.kind === 'terms_grant'), JSON.stringify(rc.items.map((r) => [r.operation, r.authority.kind])));
    await nav('Activity'); await tab('Sent and done'); await sleep(900); await shot('receipts-under-a-standing-permission');
    return { inbox: st.messages[c5], authorities: rc.items.slice(0, 3).map((r) => [r.operation, r.authority.kind]) };
  });

  await step('a write whose outcome is not known (the inbox did it, the answer was lost) is seen on Activity, asked about once with the marker the product sent, and never written again', async () => {
    c6 = ctl('open', 'whatsapp', 'Uma Example', '+15550100006').conversation;
    ctl('fault', 'timeout_after_accept');                                       // armed for the NEXT write at the inbox: the private note, which the allowance lets through
    await customer(c6, 'Hello, anyone there?'); await waitUntil(async () => (await receipts()).counts.unknown_outcome >= 1, 'an unknown outcome');
    const before = simState(); await quiet(4000);
    const after = simState(); assert(JSON.stringify(after.messages[c6]) === JSON.stringify(before.messages[c6]), 'something was sent again while the outcome was unknown');
    await nav('Activity'); await tab('Sent and done'); await sleep(1200);
    await p.getByRole('region', { name: 'Not confirmed' }).waitFor(); const banner = await p.getByRole('region', { name: 'Not confirmed' }).innerText();
    await shot('receipts-unknown-outcome-banner'); await axe('Records with an unknown outcome');
    await p.getByRole('button', { name: /Open: .*Sent, but not confirmed/ }).first().click(); await p.getByRole('button', { name: 'Ask the provider what happened' }).waitFor(); await shot('receipts-unknown-outcome-record');
    await p.getByRole('button', { name: 'Ask the provider what happened' }).click(); await sleep(1500);
    const done = await text(); assert(/The provider confirms it went out/.test(done), done.slice(0, 400));
    const fin = simState(); assert(JSON.stringify(fin.messages[c6]) === JSON.stringify(before.messages[c6]), 'reconciling sent something');
    await shot('receipts-reconciled-confirmed');
    return { banner: banner.replace(/\s+/g, ' '), inbox_before_after: [before.messages[c6], fin.messages[c6]], resent_while_unknown: false };
  });

  await step('WhatsApp in a PRODUCTION connection is a person\'s: switching to it shows what ends; then nothing is drafted or sent and the conversation is handed to a person', async () => {
    await nav('Connections'); await tab('Other services'); await p.getByRole('tab', { name: 'Which one is used' }).click(); await sleep(700);
    const role = p.locator('.card').filter({ hasText: 'Your customer inbox' }).first(); await shot('connections-which-one-is-used');
    await role.getByRole('button', { name: /See what would change if you use: .*(your own account|live)/i }).click().catch(async () => { await role.getByRole('button', { name: /See what would change/ }).first().click(); }); await sleep(900);
    const prev = role.getByRole('group', { name: 'What switching would do' }); await prev.waitFor(); const pt = await prev.innerText();
    assert(/Standing permission pol_|Standing allowance|permission/i.test(pt) && /Nothing follows you/.test(pt), pt);
    await shot('connections-switch-preview'); await axe('A switch preview');
    await prev.getByRole('button', { name: 'Switch' }).click(); await p.getByRole('region', { name: 'Switched' }).waitFor(); await sleep(600); await shot('connections-switched');
    const pols = (await api('GET', V1 + '/policies')).json.items; assert(pols.every((x) => x.state === 'revoked' || x.state === 'needs_reauthorization'), JSON.stringify(pols.map((x) => x.state)));
    c7 = ctl('open', 'whatsapp', 'Dot Example', '+15550100007').conversation;
    const before = simState(); await customer(c7, 'Hello, I would like some help'); await waitTitle(/private draft note for Dot/);
    const note = await decideCard(/Review: Write a private draft note for Dot/, null, 'production-note'); const body = label(note.rows, 'Private note (agents only, the customer never sees it)') || '';
    assert(/Needs a person/.test(body) && /not enabled/.test(body), body); await decide('approve'); await quiet(2500);
    const st = simState(); assert(outgoing(st, c7, false).length === 0, 'WhatsApp in production was answered by the product');
    assert(!(await waiting()).some((t) => /Send a reply to Dot/.test(t)), 'a reply was drafted for WhatsApp in production');
    await nav('Activity'); await tab('Sent and done'); await p.getByRole('tab', { name: 'What happened to each one' }).click(); await sleep(600);
    await p.getByRole('button', { name: /Open what happened to Dot Example/ }).click(); await p.getByText('Handed to a person').waitFor(); await shot('timeline-whatsapp-production-human-only');
    return { preview: pt.replace(/\s+/g, ' ').slice(0, 500), policies_after: pols.map((x) => x.state), note_for_the_person: body, customer_messages_sent: 0, timeline: await titles(c7) };
  });

  await step('stop everything: one control stops what runs on its own, and a message that arrives afterwards writes nothing to the inbox', async () => {
    await nav('Approvals'); await tab('Allowed on its own'); await sleep(500);
    await p.getByRole('button', { name: 'Stop everything' }).click(); await p.getByRole('group', { name: 'Stop everything now?' }).waitFor(); await shot('stop-bar-confirm');
    await p.getByRole('button', { name: 'Yes, stop everything' }).click(); await sleep(900);
    assert(/Everything is stopped/.test(await p.getByRole('region', { name: 'Stop everything' }).innerText()), 'not stopped');
    const k = (await api('GET', V1 + '/kill-switch')).json; assert(k.halted === true, JSON.stringify(k));
    const c8 = ctl('open', 'telegram', 'Ned Example', 'ned@example.invalid', '4008').conversation; await customer(c8, 'Anyone there?'); await quiet(3500);
    const st = simState(); assert((st.messages[c8] || []).every((m) => m.type === 'incoming'), 'something was written after the stop: ' + JSON.stringify(st.messages[c8]));
    await shot('stop-bar-stopped');
    await p.getByRole('button', { name: 'Let Sidekick act on its own again' }).click(); await p.getByRole('button', { name: 'Yes, let it act again' }).click(); await sleep(900);
    assert((await api('GET', V1 + '/kill-switch')).json.halted === false, 'still stopped');
    return { halted_by: k.by, inbox_after_the_stop: st.messages[c8] };
  });

  await step('every screen used passes axe in a real browser, holds at 400 px, and the session produced no console error', async () => {
    const spots = [['Approvals', 'Allowed on its own', 'permissions'], ['Activity', 'Sent and done', 'receipts'], ['Connections', 'Other services', 'connections']];
    for (const [n, t, l] of spots) { await nav(n); await tab(t); await sleep(700); await shot(l, 400); await axe(l); }
    const bad = overflow.filter((o) => !o.ok); assert(bad.length === 0, 'sideways scroll: ' + JSON.stringify(bad));
    const serious = axeRuns.reduce((n, r) => n + r.serious_or_critical, 0); assert(serious === 0, 'axe serious/critical: ' + JSON.stringify(axeRuns.filter((r) => r.serious_or_critical)));
    const unexpected = consoleErrors.filter((e) => !/status of 4(01|03|22)/.test(e)); assert(unexpected.length === 0, unexpected.join('; '));
    return { axe_screens: axeRuns.length, serious_or_critical: serious, checked_at_400px: overflow, console_errors: consoleErrors, failed_requests_4xx_in_the_page: failed };
  });
} catch (e) { steps.push({ name: 'harness', status: 'FAIL', observed: String(e && e.stack || e).slice(0, 800) }); console.log('FAIL harness | ' + String(e).slice(0, 400)); }
finally {
  const final = (() => { try { return simState(); } catch { return null; } })();
  try { await browser.close(); } catch { }
  await stopAll();
  const audit = spawnSync(PY, ['-c', `from agentic_os.integration.outbound import OutboundApprovals; a=OutboundApprovals(${JSON.stringify(path.join(w2dir, 'outbound.db'))}); import json; rows=a.audit_rows('local'); print(json.dumps({"verified": a.verify_audit(), "rows": len(rows), "entry_points": sorted({r["entry_point"] for r in rows if r["entry_point"]})}))`], { env: pyEnv, encoding: 'utf8' });
  let auditOut = null; try { auditOut = JSON.parse(audit.stdout); } catch { auditOut = { error: (audit.stderr || '').slice(-300) }; }
  steps.push({ name: 'the boundary\'s hash-chained audit verifies after the run', status: auditOut && auditOut.verified ? 'PASS' : 'FAIL', observed: auditOut });
  const bad = steps.filter((s) => s.status === 'FAIL').length;
  const ev = { title: 'W2 (omnichannel customer communication through Chatwoot) through the installed-style app, the integration screens of the Projects UI and a real browser',
    class: 'fixture-tested: a Chatwoot SIMULATOR on loopback; the signing scheme is the one Chatwoot documents and is UNVERIFIED against a live Chatwoot; nothing real-service-tested, provider-sandbox-tested or production-verified. WhatsApp production automation is gated by the owner\'s decision and shown here as human-only.',
    platform: os.platform() + ' ' + os.arch(), node: process.version, ms: Date.now() - t00, pass: steps.filter((s) => s.status === 'PASS').length, fail: bad, ports: { chatwoot_simulator: CW, receiver: RECV, sidecar: SIDE },
    steps, ui_gaps: gaps, axe: axeRuns, overflow_at_400px: overflow, console_errors: [...new Set(consoleErrors)].slice(0, 10), failed_responses: [...new Set(failed)].slice(0, 20), final_inbox_state: final, page_calls: calls.length };
  fs.writeFileSync(path.join(outDir, 'evidence.json'), JSON.stringify(ev, null, 1));
  fs.writeFileSync(path.join(scratch, 'sidecar.log'), logs.sidecar || '');
  console.log(`\nW2 UI DEMO: ${ev.pass}/${steps.length} passed; evidence in ${outDir}`);
  process.exit(bad ? 1 : 0);
}
